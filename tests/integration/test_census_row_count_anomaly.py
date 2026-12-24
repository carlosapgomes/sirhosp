"""Integration tests for recent accepted census row-count baseline queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from apps.census.models import BedStatus, CensusSnapshot
from apps.census.services import (
    MINIMUM_CENSUS_SECTORS,
    recent_accepted_census_row_counts,
)
from apps.ingestion.models import IngestionRun

_BASE_TIME = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)


def _create_census_run(
    *,
    finished_at: datetime | None,
    row_count: int,
    sector_count: int = MINIMUM_CENSUS_SECTORS,
    status: str = "succeeded",
    intent: str = "census_extraction",
) -> IngestionRun:
    run = IngestionRun.objects.create(
        status=status,
        intent=intent,
    )
    IngestionRun.objects.filter(pk=run.pk).update(finished_at=finished_at)
    run.refresh_from_db()

    if row_count > 0:
        captured_at = finished_at or _BASE_TIME
        snapshots = [
            CensusSnapshot(
                captured_at=captured_at,
                ingestion_run=run,
                setor=(
                    f"SETOR {(index % sector_count) + 1:03d}"
                    if sector_count > 0
                    else ""
                ),
                setor_codigo=str((index % max(sector_count, 1)) + 600),
                leito=f"L{index:04d}",
                prontuario="",
                nome="DESOCUPADO",
                especialidade="",
                bed_status=BedStatus.EMPTY,
            )
            for index in range(row_count)
        ]
        CensusSnapshot.objects.bulk_create(snapshots)

    return run


@pytest.mark.django_db
class TestRecentAcceptedCensusRowCounts:
    """R2: baseline query filters and caps at 10 complete runs."""

    def test_excludes_failed_future_excluded_empty_and_incomplete_runs(self):
        cutoff = _BASE_TIME
        valid_1 = _create_census_run(
            finished_at=cutoff - timedelta(hours=3),
            row_count=800,
        )
        valid_2 = _create_census_run(
            finished_at=cutoff - timedelta(hours=2),
            row_count=810,
        )
        excluded = _create_census_run(
            finished_at=cutoff - timedelta(hours=1),
            row_count=999,
        )
        # Non-matching runs that must be ignored:
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=30),
            row_count=850,
            status="failed",
        )
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=25),
            row_count=850,
            status="running",
        )
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=20),
            row_count=850,
            intent="admissions_only",
        )
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=15),
            row_count=0,
        )
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=10),
            row_count=50,
            sector_count=MINIMUM_CENSUS_SECTORS - 1,
        )
        # Exactly at cutoff (not strictly before) and after cutoff:
        _create_census_run(
            finished_at=cutoff,
            row_count=888,
        )
        _create_census_run(
            finished_at=cutoff + timedelta(minutes=10),
            row_count=889,
        )

        counts = recent_accepted_census_row_counts(
            before=cutoff,
            exclude_run_id=excluded.pk,
        )
        assert counts == [810, 800]
        assert valid_1.pk != valid_2.pk

    def test_caps_at_ten_most_recent_complete_runs(self):
        cutoff = _BASE_TIME
        # Create 12 valid runs plus 2 incomplete runs interleaved near the top
        for idx in range(1, 13):
            _create_census_run(
                finished_at=cutoff - timedelta(hours=13 - idx),
                row_count=800 + idx,
            )
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=5),
            row_count=30,
            sector_count=10,
        )
        _create_census_run(
            finished_at=cutoff - timedelta(minutes=2),
            row_count=0,
        )

        counts = recent_accepted_census_row_counts(before=cutoff)
        assert len(counts) == 10
        assert counts == [812, 811, 810, 809, 808, 807, 806, 805, 804, 803]
