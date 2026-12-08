"""Integration: historical sector attribution on the discharge interval page.

PMDS-S2 proves through PostgreSQL and the real HTTP stack that:

- only linked admissions with ``reconciliation_status`` strictly in
  ``reconciled``/``already_reconciled``, a canonical (non-merged) admission,
  matching patient record after ``strip()`` and a known start not after the
  exit can attribute a sector;
- a photograph is evidence only when it belongs to one succeeded
  ``census_extraction`` run, that run owns exactly one capture instant, the
  entire photograph reaches the public ``MINIMUM_CENSUS_SECTORS`` coverage
  gate and every row at the instant belongs to that same non-null run;
- the latest eligible photograph containing the patient decides, identical
  normalized positions collapse and distinct positions in that latest
  photograph stay ambiguous without falling back to an older position;
- the historical operational ``setor_codigo`` is the grouping key — never the
  current census, the ``Bed``/``Ward`` catalog, ``Admission.ward``, specialty,
  prefix or capacity group;
- N/V/S/A, primary attribution-loss reasons and observation-exit lag
  reconcile sector rows (including the unknown row) with the hospital
  reference;
- the sector selector distinguishes hospital (empty value) from the dedicated
  ``Setor não identificado`` sentinel and an unknown code is an actionable
  error, never a silent hospital fallback;
- the projection stays batch SQL: query count does not grow with discharges
  or distinct photographs, no source row is written and the query plan is
  captured for synthetic inputs.

All fixtures are synthetic.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from itertools import count
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.census.models import Bed, BedStatus, CensusSnapshot, Ward
from apps.census.services import (
    MINIMUM_CENSUS_SECTORS,
    validate_snapshot_completeness,
)
from apps.discharges.indicators import AnalysisPeriod, previous_complete_month
from apps.discharges.models import DischargeRecord
from apps.discharges.sector_indicators import (
    UNKNOWN_SECTOR_KEY,
    sector_projection,
)
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
    RECONCILIATION_STATUS_AMBIGUOUS,
    RECONCILIATION_STATUS_CONFLICT,
    RECONCILIATION_STATUS_INVALID_EXIT_DATETIME,
    RECONCILIATION_STATUS_PENDING,
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    Patient,
)

BAHIA = ZoneInfo("America/Bahia")
URL_NAME = "services_portal:post_medical_discharge_indicators"
UNSET = object()


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


def _at(period: AnalysisPeriod, day: int, hour: int, minute: int = 0) -> datetime:
    return _bahia(period.start.year, period.start.month, day, hour, minute)


def _shift(instant: datetime, **kwargs: float) -> datetime:
    return instant + timedelta(**kwargs)


def _run(
    *,
    status: str = "succeeded",
    intent: str = "census_extraction",
) -> IngestionRun:
    return IngestionRun.objects.create(status=status, intent=intent)


def _snapshots(
    run: IngestionRun | None,
    captured_at: datetime,
    rows: Iterable[dict[str, Any]],
) -> None:
    CensusSnapshot.objects.bulk_create(
        [
            CensusSnapshot(
                captured_at=captured_at,
                ingestion_run=run,
                setor=row["setor"],
                setor_codigo=row.get("setor_codigo", ""),
                leito=row.get("leito", "L01"),
                prontuario=row.get("prontuario", ""),
                nome=row.get("nome", "DESOCUPADO"),
                bed_status=row.get("bed_status", BedStatus.EMPTY),
            )
            for row in rows
        ]
    )


def _occupied(
    prontuario: str,
    code: str | None = "640",
    name: str = "CLINICA MEDICA",
    leito: str = "L01",
) -> dict[str, Any]:
    return {
        "prontuario": prontuario,
        "setor_codigo": "" if code is None else code,
        "setor": name,
        "leito": leito,
        "nome": "PACIENTE SINTETICO",
        "bed_status": BedStatus.OCCUPIED,
    }


def _complete_photo(
    run: IngestionRun | None,
    captured_at: datetime,
    occupied: Sequence[dict[str, Any]],
    *,
    extra_empty_sectors: int = 0,
) -> None:
    """Persist one photograph whose entire coverage reaches the public gate."""
    distinct = {row["setor"].strip() for row in occupied if row["setor"].strip()}
    empty_count = max(0, MINIMUM_CENSUS_SECTORS - len(distinct)) + extra_empty_sectors
    empty_rows = [
        {
            "setor": f"SETOR CENSO {index:03d}",
            "setor_codigo": f"E{index:03d}",
            "leito": f"E{index:03d}",
        }
        for index in range(empty_count)
    ]
    _snapshots(run, captured_at, [*empty_rows, *occupied])


def _partial_photo(
    run: IngestionRun | None,
    captured_at: datetime,
    occupied: Sequence[dict[str, Any]],
) -> None:
    """Persist one photograph below the public sector-coverage gate."""
    rows = [
        {
            "setor": f"PARCIAL {index:02d}",
            "setor_codigo": f"P{index:02d}",
            "leito": f"P{index:02d}",
        }
        for index in range(MINIMUM_CENSUS_SECTORS - 1)
    ]
    _snapshots(run, captured_at, [*rows, *occupied])


def _patient(record: str) -> Patient:
    return Patient.objects.create(
        patient_source_key=record,
        source_system="tasy",
        name="PACIENTE SINTETICO",
    )


def _admission(
    record: str,
    start: datetime | None,
    *,
    patient_key: str | None = None,
    patient: Patient | None = None,
    merged_into: Admission | None = None,
) -> Admission:
    return Admission.objects.create(
        patient=patient or _patient(patient_key or record),
        source_system="tasy",
        source_admission_key=f"ADM-{record}-{next(_ADMISSION_SEQUENCE)}",
        admission_date=start,
        merged_into=merged_into,
        ward="SETOR ATUAL DO CADASTRO",
    )


_ADMISSION_SEQUENCE = count(1)


def _discharge(
    record: str,
    *,
    exit_at: datetime,
    admission: Admission | None = None,
    admission_start: datetime | None | object = UNSET,
    alta_em: datetime | None | object = UNSET,
    status: str = RECONCILIATION_STATUS_RECONCILED,
    leito: str = "",
    link: bool = True,
) -> DischargeRecord:
    if admission is None and link:
        if admission_start is UNSET:
            resolved_start: datetime | None = exit_at - timedelta(days=10)
        elif admission_start is None or isinstance(admission_start, datetime):
            resolved_start = admission_start
        else:  # pragma: no cover - guards a test typo
            raise TypeError("admission_start must be a datetime, None or UNSET")
        admission = _admission(record, resolved_start)

    if alta_em is UNSET:
        resolved_alta: datetime | None = exit_at - timedelta(hours=6)
    elif alta_em is None or isinstance(alta_em, datetime):
        resolved_alta = alta_em
    else:  # pragma: no cover - guards a test typo
        raise TypeError("alta_em must be a datetime, None or UNSET")

    return DischargeRecord.objects.create(
        prontuario=record,
        data_internacao=f"INT-{record}-{next(_ADMISSION_SEQUENCE)}",
        nome="PACIENTE SINTETICO",
        leito=leito,
        alta_em=resolved_alta,
        saida_em=exit_at,
        admission=admission,
        reconciliation_status=status,
    )


def _page_url() -> str:
    return reverse(URL_NAME)


def _visible_text(response) -> str:
    return re.sub(r"\s+", " ", response.content.decode())


def _projection_for(period: AnalysisPeriod):
    return sector_projection(period)


@pytest.fixture
def period() -> AnalysisPeriod:
    return previous_complete_month(timezone.now())


@pytest.mark.django_db
class TestHistoricalAttributionGates:
    """Every gate that can withhold a historical sector stays explicit."""

    def test_unique_position_in_linked_admission_is_identified(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.hospital_row.both == 1
        assert projection.sector_rows[0].code == "640"
        assert projection.sector_rows[0].name == "CLINICA MEDICA"
        assert projection.max_lag_hours == pytest.approx(7.0)

    def test_wrong_patient_in_linked_admission_is_not_rematched(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        admission = _admission("P1", exit_at - timedelta(days=10), patient_key="OUTRO")
        _discharge("P1", exit_at=exit_at, admission=admission)

        projection = _projection_for(period)

        assert projection.attribution.link_inconsistent == 1
        assert projection.attribution.identified == 0
        assert projection.unknown_row.captured == 1

    @pytest.mark.parametrize(
        "status",
        [
            RECONCILIATION_STATUS_PENDING,
            RECONCILIATION_STATUS_CONFLICT,
            RECONCILIATION_STATUS_AMBIGUOUS,
            RECONCILIATION_STATUS_INVALID_EXIT_DATETIME,
        ],
    )
    def test_status_outside_allowlist_is_unknown(
        self, period: AnalysisPeriod, status: str
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at, status=status)

        projection = _projection_for(period)

        assert projection.attribution.link_inconsistent == 1
        assert projection.attribution.identified == 0

    def test_already_reconciled_is_accepted(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge(
            "P1",
            exit_at=exit_at,
            status=RECONCILIATION_STATUS_ALREADY_RECONCILED,
        )

        projection = _projection_for(period)

        assert projection.attribution.identified == 1

    def test_merged_admission_is_unknown(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        canonical = _admission("P1", exit_at - timedelta(days=10))
        merged = _admission(
            "P1",
            exit_at - timedelta(days=10),
            patient=canonical.patient,
            merged_into=canonical,
        )
        _discharge("P1", exit_at=exit_at, admission=merged)

        projection = _projection_for(period)

        assert projection.attribution.link_inconsistent == 1
        assert projection.attribution.identified == 0

    def test_missing_link_is_unknown(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        _discharge("P1", exit_at=exit_at, link=False)

        projection = _projection_for(period)

        assert projection.attribution.link_inconsistent == 1

    def test_missing_admission_start_is_unknown(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at, admission_start=None)

        projection = _projection_for(period)

        assert projection.attribution.no_admission_start == 1
        assert projection.attribution.identified == 0

    def test_start_after_exit_is_unknown(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at, admission_start=exit_at + timedelta(hours=1))

        projection = _projection_for(period)

        assert projection.attribution.no_admission_start == 1

    def test_failed_run_is_not_evidence(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        run = _run(status="failed")
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_partial_photograph_is_not_evidence(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _partial_photo(
            run,
            _at(period, 10, 7),
            [_occupied("P1", name="PARCIAL 00", leito="P00")],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_coverage_counts_the_entire_photograph_not_only_the_cohort(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        # The photograph has 40 sectors but the cohort projects only one row.
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1

    def test_mixed_provenance_at_the_capture_is_not_evidence(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        other = _run()
        captured_at = _at(period, 10, 7)
        _complete_photo(run, captured_at, [_occupied("P1")])
        _snapshots(
            other,
            captured_at,
            [{"setor": "OUTRA EXECUCAO", "setor_codigo": "X1", "leito": "X1"}],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_run_with_more_than_one_capture_instant_is_not_evidence(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        # The second instant is outside the admission interval but still makes
        # the execution ambiguous; brevity never turns it into evidence.
        _snapshots(
            run,
            _at(period, 10, 20),
            [{"setor": "SEGUNDO INSTANTE", "setor_codigo": "S1", "leito": "S1"}],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_null_provenance_at_the_capture_is_not_evidence(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        captured_at = _at(period, 10, 7)
        _complete_photo(None, captured_at, [_occupied("P1")])
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_photograph_outside_the_admission_interval_is_not_evidence(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge(
            "P1",
            exit_at=exit_at,
            admission_start=_at(period, 10, 8),
        )

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_non_occupied_row_is_not_evidence(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _snapshots(
            run,
            _at(period, 10, 7),
            [
                {
                    "setor": f"SETOR {index:02d}",
                    "setor_codigo": f"S{index:02d}",
                    "leito": f"S{index:02d}",
                }
                for index in range(MINIMUM_CENSUS_SECTORS)
            ],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.no_eligible_photograph == 1

    def test_observation_older_than_any_arbitrary_cutoff_is_still_used(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 28, 14)
        run = _run()
        captured_at = exit_at - timedelta(days=90)
        _complete_photo(run, captured_at, [_occupied("P1")])
        _discharge(
            "P1",
            exit_at=exit_at,
            admission_start=captured_at - timedelta(days=1),
        )

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.max_lag_hours == pytest.approx(90 * 24.0)


@pytest.mark.django_db
class TestLatestPosition:
    """Only the latest eligible photograph decides; ambiguity never retreats."""

    def test_identical_normalized_positions_collapse(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(
            run,
            _at(period, 10, 7),
            [_occupied("P1"), _occupied("P1")],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.attribution.ambiguous_position == 0

    def test_latest_ambiguous_position_does_not_fall_back(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(),
            _at(period, 9, 7),
            [_occupied("P1", leito="L01")],
        )
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [
                _occupied("P1", leito="L01"),
                _occupied("P1", leito="L02"),
            ],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.ambiguous_position == 1
        assert projection.attribution.identified == 0
        assert projection.unknown_row.max_lag_hours == pytest.approx(7.0)

    def test_latest_missing_code_does_not_fall_back(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(_run(), _at(period, 9, 7), [_occupied("P1", code="640")])
        _complete_photo(_run(), _at(period, 10, 7), [_occupied("P1", code="")])
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.missing_code == 1
        assert projection.attribution.identified == 0

    def test_latest_photo_without_the_patient_keeps_the_last_containing_photo(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(_run(), _at(period, 8, 7), [_occupied("P1")])
        _complete_photo(_run(), _at(period, 9, 7), [])
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.max_lag_hours == pytest.approx(48 + 7.0)

    def test_whitespace_is_normalized_for_patient_and_position(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(
            run,
            _at(period, 10, 7),
            [_occupied("  P1  ", code=" 640 ", name=" CLINICA MEDICA ", leito=" L01 ")],
        )
        _discharge("  P1  ", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.sector_rows[0].code == "640"
        assert projection.sector_rows[0].name == "CLINICA MEDICA"


@pytest.mark.django_db
class TestStripWhitespaceEquivalence:
    """SQL normalization must remove the same characters as Python ``strip()``.

    PostgreSQL's default ``TRIM`` removes only spaces. The attribution SQL
    therefore uses the explicit Python-whitespace set, and these regressions
    exercise tabs, newlines, Unicode spaces and Python-only control whitespace
    that a plain ``TRIM`` leaves untouched.
    """

    def test_non_space_whitespace_matches_patient_across_sources(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [
                _occupied(
                    "\u00a0P1\u2003",
                    code="\t640\n",
                    name="\x1cCLINICA MEDICA\x1f",
                    leito="\tL01\n",
                )
            ],
        )
        admission = _admission(
            "P1", exit_at - timedelta(days=10), patient_key="P1"
        )
        _discharge("\tP1\n", exit_at=exit_at, admission=admission)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.attribution.link_inconsistent == 0
        assert projection.sector_rows[0].code == "640"
        assert projection.sector_rows[0].name == "CLINICA MEDICA"

    def test_whitespace_only_code_is_missing_code(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [
                _occupied("P1", code="\t", name="CLINICA", leito="L01"),
                _occupied("P1", code="\u00a0", name="CLINICA", leito="L01"),
            ],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.missing_code == 1
        assert projection.attribution.ambiguous_position == 0
        assert projection.attribution.identified == 0
        assert projection.sector_rows == ()

    def test_duplicate_positions_differing_only_by_whitespace_collapse(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [
                _occupied("P1", code="640", name="CLINICA", leito="L01"),
                _occupied(
                    "P1",
                    code="640\t",
                    name="CLINICA\n",
                    leito="L01\u00a0",
                ),
            ],
        )
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.attribution.ambiguous_position == 0
        assert projection.sector_rows[0].code == "640"

    def test_public_completeness_gate_and_sql_capture_agree(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        captured_at = _at(period, 10, 7)
        real_names = [
            f"SETOR REAL {index:02d}"
            for index in range(MINIMUM_CENSUS_SECTORS - 1)
        ]
        rows = [
            {
                "setor": name,
                "setor_codigo": f"R{index:02d}",
                "leito": f"R{index:02d}",
            }
            for index, name in enumerate(real_names)
        ]
        rows.extend(
            [
                {"setor": "\t", "setor_codigo": "WS1", "leito": "WS1"},
                {"setor": "\u00a0", "setor_codigo": "WS2", "leito": "WS2"},
                _occupied("P1", name=real_names[0]),
            ]
        )
        _snapshots(_run(), captured_at, rows)
        _discharge("P1", exit_at=exit_at)

        public_gate = validate_snapshot_completeness(
            CensusSnapshot.objects.filter(captured_at=captured_at)
        )
        projection = _projection_for(period)

        assert public_gate["sector_count"] == MINIMUM_CENSUS_SECTORS - 1
        assert public_gate["accepted"] is False
        assert projection.attribution.no_eligible_photograph == 1
        assert projection.attribution.identified == 0


@pytest.mark.django_db
class TestHistoricalSectorKey:
    """Current catalogs and derived fields never replace historical evidence."""

    def test_current_census_and_catalog_do_not_override_history(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(), _at(period, 10, 7), [_occupied("P1", code="640")]
        )
        _complete_photo(
            _run(),
            exit_at + timedelta(hours=2),
            [_occupied("P1", code="999")],
        )
        current_ward = Ward.objects.create(
            source_code="999", name="SETOR ATUAL DO CADASTRO"
        )
        Bed.objects.create(ward=current_ward, code="L01")
        _discharge("P1", exit_at=exit_at)

        projection = _projection_for(period)

        assert [row.code for row in projection.sector_rows] == ["640"]

    def test_same_name_distinct_codes_remain_separate_rows(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(
            run,
            _at(period, 10, 7),
            [
                _occupied("P1", code="640", name="CLINICA"),
                _occupied("P2", code="641", name="CLINICA", leito="L02"),
            ],
        )
        _discharge("P1", exit_at=exit_at)
        _discharge("P2", exit_at=exit_at)

        projection = _projection_for(period)

        assert [row.code for row in projection.sector_rows] == ["640", "641"]

    def test_display_name_comes_from_the_most_recent_observation(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 12, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [_occupied("P1", code="640", name="NOME ANTIGO")],
        )
        _complete_photo(
            _run(),
            _at(period, 12, 7),
            [_occupied("P2", code="640", name="NOME NOVO", leito="L02")],
        )
        _discharge("P1", exit_at=_at(period, 11, 14))
        _discharge("P2", exit_at=exit_at)

        projection = _projection_for(period)

        row = next(row for row in projection.sector_rows if row.code == "640")
        assert row.name == "NOME NOVO"

    def test_name_tie_break_is_deterministic(
        self, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [
                _occupied("P1", code="640", name="ZETA"),
                _occupied("P2", code="640", name="ALFA", leito="L02"),
            ],
        )
        _discharge("P1", exit_at=exit_at)
        _discharge("P2", exit_at=exit_at)

        first = _projection_for(period)
        second = _projection_for(period)

        row = next(row for row in first.sector_rows if row.code == "640")
        row_again = next(row for row in second.sector_rows if row.code == "640")
        assert row.name == row_again.name == "ZETA"


@pytest.mark.django_db
class TestCoverageAndReconciliationOnPage:
    """The page renders N/V/S/A, unknown reasons, lag and reconciled totals."""

    def _seed_10_8_9_7(self, period: AnalysisPeriod) -> None:
        exit_at = _at(period, 10, 14)
        occupied = [
            _occupied(f"P{index}", leito=f"L{index:02d}")
            for index in range(1, 8)
        ]
        occupied.append(_occupied("P9", leito="L09"))
        occupied.append(_occupied("P10", leito="L10"))
        _complete_photo(_run(), _at(period, 10, 7), occupied)
        for index in range(1, 8):
            _discharge(f"P{index}", exit_at=exit_at)
        _discharge("P8", exit_at=exit_at, link=False)
        _discharge("P9", exit_at=exit_at, alta_em=None)
        _discharge("P10", exit_at=exit_at, alta_em=exit_at + timedelta(hours=1))

    def test_10_8_9_7_percentages_and_reconciliation(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_10_8_9_7(period)

        response = admin_client.get(_page_url())
        projection = response.context["projection"]

        assert response.status_code == 200
        assert projection.hospital_row.captured == 10
        assert projection.hospital_row.valid == 8
        assert projection.hospital_row.sector_known == 9
        assert projection.hospital_row.both == 7
        assert sum(row.captured for row in projection.table_rows) == 10
        assert sum(row.valid for row in projection.table_rows) == 8
        assert sum(row.bed_hours for row in projection.table_rows) == pytest.approx(
            projection.hospital_row.bed_hours
        )

        content = _visible_text(response)
        assert "8 de 10" in content
        assert "9 de 10" in content
        assert "7 de 10" in content
        assert "80,0" in content
        assert "90,0" in content
        assert "70,0" in content
        assert "Setor não identificado" in content

    def test_primary_attribution_loss_reasons_are_rendered(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _discharge("LINK", exit_at=exit_at, link=False)
        _discharge("START", exit_at=exit_at, admission_start=None)
        _discharge("PHOTO", exit_at=exit_at)
        _complete_photo(
            _run(),
            _at(period, 9, 7),
            [_occupied("AMB1", leito="A1"), _occupied("AMB1", leito="A2")],
        )
        _discharge("AMB1", exit_at=exit_at)
        _complete_photo(_run(), _at(period, 10, 7), [_occupied("AMB1", code="")])

        response = admin_client.get(_page_url())
        projection = response.context["projection"]

        assert projection.attribution.link_inconsistent == 1
        assert projection.attribution.no_admission_start == 1
        assert projection.attribution.no_eligible_photograph >= 1
        assert projection.attribution.missing_code == 1
        content = _visible_text(response)
        assert "Vínculo ausente ou inconsistente" in content
        assert "Sem início de internação válido" in content
        assert "Sem fotografia censitária elegível" in content
        assert "Código de setor ausente" in content

    def test_max_lag_is_rendered_per_sector_and_globally(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1")])
        _discharge("P1", exit_at=exit_at)

        response = admin_client.get(_page_url())
        projection = response.context["projection"]

        assert projection.max_lag_hours == pytest.approx(7.0)
        content = _visible_text(response)
        assert "Defasagem máxima" in content
        assert "7,0" in content


@pytest.mark.django_db
class TestSectorSelectionOnPage:
    """Selection updates metrics while the hospital reference stays complete."""

    def _seed_two_sectors(self, period: AnalysisPeriod) -> None:
        first_exit = _at(period, 10, 14)
        second_exit = _at(period, 11, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [_occupied("P1", code="640", name="CLINICA")],
        )
        _complete_photo(
            _run(),
            _at(period, 11, 7),
            [_occupied("P2", code="641", name="UTI", leito="L02")],
        )
        _discharge("P1", exit_at=first_exit, alta_em=first_exit - timedelta(hours=6))
        _discharge("P2", exit_at=second_exit, alta_em=second_exit - timedelta(hours=10))
        _discharge(
            "P3",
            exit_at=first_exit,
            alta_em=first_exit - timedelta(hours=20),
            link=False,
        )

    def test_empty_selection_is_hospital(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_two_sectors(period)

        response = admin_client.get(_page_url())
        selected = response.context["selected_row"]

        assert response.status_code == 200
        assert selected.is_hospital is True
        assert selected.captured == 3
        assert response.context["indicators"].partition.captured == 3

    def test_known_sector_updates_metrics_and_keeps_hospital_reference(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_two_sectors(period)

        response = admin_client.get(_page_url(), {"setor": "sector:640"})
        selected = response.context["selected_row"]
        hospital = response.context["indicators"]

        assert response.status_code == 200
        assert selected.code == "640"
        assert selected.captured == 1
        assert selected.median_hours == pytest.approx(6.0)
        assert hospital.partition.captured == 3
        assert hospital.median_hours == pytest.approx(10.0)
        assert hospital.partition.captured != selected.captured
        content = _visible_text(response)
        assert "Escopo selecionado" in content
        assert "Referência hospitalar" in content

    def test_source_code_equal_to_unknown_sentinel_stays_selectable(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        _complete_photo(
            _run(),
            _at(period, 10, 7),
            [
                _occupied("P1", code=UNKNOWN_SECTOR_KEY, name="CODIGO RESERVADO"),
                _occupied(
                    "P2",
                    code="sector:640",
                    name="CODIGO PREFIXADO",
                    leito="L02",
                ),
            ],
        )
        _discharge("P1", exit_at=exit_at)
        _discharge("P2", exit_at=exit_at)
        _discharge("P3", exit_at=exit_at, link=False)

        response = admin_client.get(
            _page_url(), {"setor": f"sector:{UNKNOWN_SECTOR_KEY}"}
        )
        selected = response.context["selected_row"]
        content = _visible_text(response)

        assert response.status_code == 200
        assert selected.code == UNKNOWN_SECTOR_KEY
        assert selected.is_unknown is False
        assert selected.captured == 1
        assert "__unknown__ — CODIGO RESERVADO" in content

        raw_content = response.content.decode()
        assert f'value="sector:{UNKNOWN_SECTOR_KEY}"' in raw_content
        assert f'value="{UNKNOWN_SECTOR_KEY}"' in raw_content
        assert f"?setor=sector%3A{UNKNOWN_SECTOR_KEY}" in raw_content

        prefix_like = admin_client.get(
            _page_url(), {"setor": "sector:sector:640"}
        )
        assert prefix_like.context["selected_row"].code == "sector:640"

        unknown = admin_client.get(
            _page_url(), {"setor": UNKNOWN_SECTOR_KEY}
        ).context["selected_row"]
        assert unknown.is_unknown is True
        assert unknown.captured == 1

        unencoded = admin_client.get(_page_url(), {"setor": "640"})
        assert unencoded.status_code == 400

    def test_unknown_sentinel_selects_unknown_row(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_two_sectors(period)

        response = admin_client.get(_page_url(), {"setor": UNKNOWN_SECTOR_KEY})
        selected = response.context["selected_row"]

        assert response.status_code == 200
        assert selected.is_unknown is True
        assert selected.is_hospital is False
        assert selected.captured == 1
        assert response.context["indicators"].partition.captured == 3

    def test_empty_and_unknown_values_are_distinct(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_two_sectors(period)

        hospital = admin_client.get(_page_url(), {"setor": ""}).context["selected_row"]
        unknown = admin_client.get(
            _page_url(), {"setor": UNKNOWN_SECTOR_KEY}
        ).context["selected_row"]

        assert hospital.is_hospital is True
        assert unknown.is_unknown is True
        assert hospital is not unknown

    def test_missing_discharge_leito_does_not_block_attribution(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        exit_at = _at(period, 10, 14)
        run = _run()
        _complete_photo(run, _at(period, 10, 7), [_occupied("P1", leito="L01")])
        _discharge("P1", exit_at=exit_at, leito="")

        projection = _projection_for(period)

        assert projection.attribution.identified == 1
        assert projection.sector_rows[0].code == "640"

    def test_invalid_sector_is_actionable_and_not_a_silent_fallback(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_two_sectors(period)

        response = admin_client.get(_page_url(), {"setor": "NAO-EXISTE"})
        content = _visible_text(response)

        assert response.status_code == 400
        assert response["Cache-Control"] == "private, no-store"
        assert "não existe" in content
        assert "Limpar filtro de setor" in content
        assert reverse(URL_NAME) in content

    def test_page_exposes_selector_unknown_option_and_methodology(
        self, admin_client: Client, period: AnalysisPeriod
    ) -> None:
        self._seed_two_sectors(period)

        response = admin_client.get(_page_url())
        content = response.content.decode()

        assert 'name="setor"' in content
        assert 'value="sector:640"' in content
        assert f'value="{UNKNOWN_SECTOR_KEY}"' in content
        assert "Setor não identificado" in content
        assert "último censo" in content.lower()
        assert "não reparte transferências" in content
        assert "não há corte arbitrário" in content.lower()


@pytest.mark.django_db
class TestBatchQueriesAndReadOnly:
    """Query count is constant and the projection never writes the sources."""

    def _shared_scene(
        self, period: AnalysisPeriod, size: int, *, prefix: str, photo_day: int
    ) -> None:
        exit_at = _at(period, 10, 14)
        occupied = [
            _occupied(f"{prefix}{index:03d}", leito=f"L{index:03d}")
            for index in range(size)
        ]
        _complete_photo(_run(), _at(period, photo_day, 7), occupied)
        patients = [
            Patient(
                patient_source_key=f"{prefix}{index:03d}",
                source_system="tasy",
                name="PACIENTE SINTETICO",
            )
            for index in range(size)
        ]
        Patient.objects.bulk_create(patients)
        admissions = [
            Admission(
                patient=patient,
                source_system="tasy",
                source_admission_key=f"ADM-{prefix}-{index}",
                admission_date=exit_at - timedelta(days=10),
            )
            for index, patient in enumerate(patients)
        ]
        Admission.objects.bulk_create(admissions)
        DischargeRecord.objects.bulk_create(
            [
                DischargeRecord(
                    prontuario=f"{prefix}{index:03d}",
                    data_internacao=f"INT-{prefix}-{index}",
                    nome="PACIENTE SINTETICO",
                    alta_em=exit_at - timedelta(hours=6),
                    saida_em=exit_at,
                    admission=admission,
                    reconciliation_status=RECONCILIATION_STATUS_RECONCILED,
                )
                for index, admission in enumerate(admissions)
            ]
        )

    def _distinct_photo_scene(
        self, period: AnalysisPeriod, size: int, *, prefix: str, hour_offset: int
    ) -> None:
        exit_at = _at(period, 10, 14)
        patients = [
            Patient(
                patient_source_key=f"{prefix}{index:03d}",
                source_system="tasy",
                name="PACIENTE SINTETICO",
            )
            for index in range(size)
        ]
        Patient.objects.bulk_create(patients)
        admissions = [
            Admission(
                patient=patient,
                source_system="tasy",
                source_admission_key=f"ADM-{prefix}-{index}",
                admission_date=exit_at - timedelta(days=30),
            )
            for index, patient in enumerate(patients)
        ]
        Admission.objects.bulk_create(admissions)
        captured_base = _at(period, 1, 0)
        for index in range(size):
            _complete_photo(
                _run(),
                captured_base + timedelta(hours=hour_offset + index),
                [_occupied(f"{prefix}{index:03d}", leito=f"Q{index:03d}")],
            )
        DischargeRecord.objects.bulk_create(
            [
                DischargeRecord(
                    prontuario=f"{prefix}{index:03d}",
                    data_internacao=f"INT-{prefix}-{index}",
                    nome="PACIENTE SINTETICO",
                    alta_em=exit_at - timedelta(hours=6),
                    saida_em=exit_at,
                    admission=admission,
                    reconciliation_status=RECONCILIATION_STATUS_RECONCILED,
                )
                for index, admission in enumerate(admissions)
            ]
        )

    def test_query_count_is_constant_for_10_and_100_shared_discharges(
        self, period: AnalysisPeriod
    ) -> None:
        self._shared_scene(period, 10, prefix="A", photo_day=5)
        with CaptureQueriesContext(connection) as small:
            small_projection = _projection_for(period)
        self._shared_scene(period, 100, prefix="B", photo_day=6)
        with CaptureQueriesContext(connection) as large:
            large_projection = _projection_for(period)

        print(
            "PMDS-S2 shared-photograph batch queries:",
            f"10={len(small.captured_queries)}",
            f"100={len(large.captured_queries)}",
        )
        assert len(small.captured_queries) == 1
        assert len(large.captured_queries) == 1
        assert small_projection.hospital_row.captured == 10
        assert large_projection.hospital_row.captured == 110

    def test_query_count_is_constant_as_distinct_photographs_grow(
        self, period: AnalysisPeriod
    ) -> None:
        self._distinct_photo_scene(period, 10, prefix="C", hour_offset=0)
        with CaptureQueriesContext(connection) as small:
            small_projection = _projection_for(period)
        self._distinct_photo_scene(period, 40, prefix="D", hour_offset=100)
        with CaptureQueriesContext(connection) as large:
            large_projection = _projection_for(period)

        print(
            "PMDS-S2 distinct-photograph batch queries:",
            f"10={len(small.captured_queries)}",
            f"40={len(large.captured_queries)}",
        )
        assert len(small.captured_queries) == 1
        assert len(large.captured_queries) == 1
        assert small_projection.hospital_row.captured == 10
        assert large_projection.hospital_row.captured == 50

    def test_projection_does_not_mutate_sources(
        self, period: AnalysisPeriod
    ) -> None:
        self._shared_scene(period, 10, prefix="E", photo_day=5)
        counts_before = {
            "discharges": DischargeRecord.objects.count(),
            "admissions": Admission.all_objects.count(),
            "patients": Patient.objects.count(),
            "snapshots": CensusSnapshot.objects.count(),
            "runs": IngestionRun.objects.count(),
        }

        _projection_for(period)

        assert counts_before == {
            "discharges": DischargeRecord.objects.count(),
            "admissions": Admission.all_objects.count(),
            "patients": Patient.objects.count(),
            "snapshots": CensusSnapshot.objects.count(),
            "runs": IngestionRun.objects.count(),
        }

    def test_query_plan_is_captured_for_synthetic_inputs(
        self, period: AnalysisPeriod
    ) -> None:
        self._shared_scene(period, 10, prefix="F", photo_day=5)
        with CaptureQueriesContext(connection) as captured:
            _projection_for(period)

        assert len(captured.captured_queries) == 1
        sql = captured.captured_queries[0]["sql"]
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (FORMAT JSON) " + sql)
            plan = cursor.fetchone()[0]

        assert isinstance(plan, list) and plan
        assert "Plan" in plan[0]
        assert "EXPLAIN" not in sql
        print(
            "PMDS-S2 attribution query plan:",
            json.dumps(plan, indent=2, default=str),
        )
