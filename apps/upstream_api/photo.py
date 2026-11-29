"""Current inpatients photo resolution (design D3, D10; v1.2 dedup).

The photo always equals one completed census cycle: the latest
``census_extraction`` run with ``status = succeeded`` that holds at least one
snapshot row, ordered by the minimum row ``captured_at`` descending and then by
run primary key descending. ``finished_at`` never decides. Rows are read by
that run, validated for non-empty ``nome`` (D10), deduplicated deterministically
by ``prontuario.strip()``, and ordered by ``setor``, ``setor_codigo``,
``leito``, ``prontuario`` and row primary key ascending, so two cycles are
never mixed and legacy rows without a run never surface. The served run primary
key travels as ``cycle_seq`` so consumers can order and deduplicate photos
without relying on wall-clock time.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import cast

from django.db.models import Min

from apps.census.models import BedStatus, CensusSnapshot
from apps.ingestion.models import IngestionRun

CENSUS_EXTRACTION_INTENT = "census_extraction"
SUCCEEDED_STATUS = "succeeded"

logger = logging.getLogger("apps.upstream_api")
_EPOCH_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class CurrentPhoto:
    """One completed census cycle as served upstream.

    ``cycle_seq`` is the served run primary key: equal
    (``captured_at``, ``cycle_seq``) pairs denote the same photo, and a later
    cycle always carries the greater ``cycle_seq``.
    """

    captured_at: datetime
    cycle_seq: int
    rows: list[CensusSnapshot]


@dataclass(frozen=True, slots=True)
class DeduplicationSummary:
    """Aggregate-only counters for one photo deduplication pass (no PHI)."""

    raw_rows: int
    unique_rows: int
    dropped_total: int
    dropped_same_bed: int
    dropped_different_bed: int
    dropped_divergent_name: int


class InvalidPhotoRow(Exception):
    """A patient row violates the wire contract, so the whole photo is refused.

    Omitting the row would silently corrupt the consumer roster and inventing a
    name is forbidden, so one bad row fails the photo closed (D10).
    """


def _normalize_name(value: str) -> str:
    return " ".join(value.split()).casefold()


def _bed_key(row: CensusSnapshot) -> tuple[str, str, str]:
    return (row.setor_codigo.strip(), row.setor.strip(), row.leito.strip())


def _winner_key(
    row: CensusSnapshot,
) -> tuple[bool, bool, datetime, bool, datetime, bool, bool, int]:
    """Total-order precedence key selecting the surviving row per prontuario."""
    return (
        row.bed_status == BedStatus.OCCUPIED,
        row.source_movement_at is not None,
        row.source_movement_at or _EPOCH_MIN_UTC,
        row.source_admission_at is not None,
        row.source_admission_at or _EPOCH_MIN_UTC,
        bool(row.leito.strip()),
        bool(row.especialidade.strip()),
        row.pk,
    )


def _deduplicate_patient_rows(
    rows: list[CensusSnapshot],
) -> tuple[list[CensusSnapshot], DeduplicationSummary]:
    """Collapse duplicate prontuario rows deterministically in wire order."""
    grouped: dict[str, list[CensusSnapshot]] = defaultdict(list)
    for row in rows:
        grouped[row.prontuario.strip()].append(row)

    winners: list[CensusSnapshot] = []
    dropped_same_bed = 0
    dropped_different_bed = 0
    dropped_divergent_name = 0

    for group in grouped.values():
        winner = max(group, key=_winner_key)
        winners.append(winner)
        if len(group) == 1:
            continue
        winner_bed = _bed_key(winner)
        winner_name = _normalize_name(winner.nome)
        for row in group:
            if row.pk == winner.pk:
                continue
            if _bed_key(row) == winner_bed:
                dropped_same_bed += 1
            else:
                dropped_different_bed += 1
            if _normalize_name(row.nome) != winner_name:
                dropped_divergent_name += 1

    winners.sort(
        key=lambda row: (
            row.setor,
            row.setor_codigo,
            row.leito,
            row.prontuario,
            row.pk,
        )
    )
    raw_rows = len(rows)
    unique_rows = len(winners)
    summary = DeduplicationSummary(
        raw_rows=raw_rows,
        unique_rows=unique_rows,
        dropped_total=raw_rows - unique_rows,
        dropped_same_bed=dropped_same_bed,
        dropped_different_bed=dropped_different_bed,
        dropped_divergent_name=dropped_divergent_name,
    )
    return winners, summary


def latest_eligible_run() -> IngestionRun | None:
    """Latest succeeded census cycle holding at least one snapshot row."""
    return (
        IngestionRun.objects.filter(
            intent=CENSUS_EXTRACTION_INTENT,
            status=SUCCEEDED_STATUS,
        )
        .annotate(photo_captured_at=Min("census_snapshots__captured_at"))
        .filter(photo_captured_at__isnull=False)
        .order_by("-photo_captured_at", "-pk")
        .first()
    )


def photo_captured_at(run: IngestionRun) -> datetime:
    """Capture timestamp shared by every row of the cycle (photo identity)."""
    captured_at = run.census_snapshots.aggregate(value=Min("captured_at"))["value"]
    if captured_at is None:
        raise InvalidPhotoRow("eligible run lost its rows")
    return cast(datetime, captured_at)


def patient_rows(run: IngestionRun) -> list[CensusSnapshot]:
    """Deduplicated patient rows of one cycle in wire order.

    A blank name on any raw row refuses the whole photo before deduplication
    (D10).
    """
    rows = list(
        CensusSnapshot.objects.filter(ingestion_run_id=run.pk)
        .exclude(prontuario="")
        .order_by("setor", "setor_codigo", "leito", "prontuario", "pk")
    )
    for row in rows:
        if not row.nome.strip():
            raise InvalidPhotoRow("patient row without a name")

    winners, summary = _deduplicate_patient_rows(rows)
    if summary.dropped_total > 0:
        logger.info(
            "upstream_api_photo_dedup cycle_seq=%d raw_rows=%d unique_rows=%d "
            "dropped_total=%d dropped_same_bed=%d dropped_different_bed=%d "
            "dropped_divergent_name=%d",
            run.pk,
            summary.raw_rows,
            summary.unique_rows,
            summary.dropped_total,
            summary.dropped_same_bed,
            summary.dropped_different_bed,
            summary.dropped_divergent_name,
        )
    return winners


def build_current_photo() -> CurrentPhoto | None:
    """``CurrentPhoto`` of the latest eligible cycle, or ``None`` when absent."""
    run = latest_eligible_run()
    if run is None:
        return None
    return CurrentPhoto(
        captured_at=photo_captured_at(run),
        cycle_seq=run.pk,
        rows=patient_rows(run),
    )
