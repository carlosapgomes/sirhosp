"""Available (non-occupied) bed queries from the latest accepted census run."""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.bed_management.sectors import classify_sector_mode, normalize_mode
from apps.census.bed_ordering import natural_bed_key
from apps.census.models import (
    BedStatus,
    CapacityCatalogVersion,
    CapacitySectorMembership,
    CensusSnapshot,
    OccupancyMeasurement,
)
from apps.census.occupancy import _OPERATIONAL_MARKERS
from apps.census.services import (
    resolve_single_census_run,
    validate_snapshot_completeness,
)
from apps.ingestion.models import IngestionRun, IngestionRunStageMetric

BAHIA_TZ = ZoneInfo("America/Bahia")
_EPOCH_MIN = datetime.min.replace(tzinfo=UTC)
_CENSUS_EXTRACTION_INTENT = "census_extraction"

OVERDUE_KIND_INTERNAL = "reserva_interna"
OVERDUE_KIND_REGULATION = "reserva_regulacao"
OVERDUE_THRESHOLDS_HOURS: dict[str, tuple[str, int]] = {
    "RESERVA INTERNA": (OVERDUE_KIND_INTERNAL, 48),
    "RESERVA REGULACAO": (OVERDUE_KIND_REGULATION, 24),
}


@dataclass(frozen=True)
class AvailableBedRow:
    """One deduplicated physical non-occupied (or divergent) bed row."""

    unit_key: str
    unit_label: str
    source_code: str
    source_name: str
    bed: str
    bed_status: str
    situation_label: str
    movement_display: str
    is_divergent: bool
    divergence_detail: str
    mode: str
    overdue_kind: str | None = None
    overdue_elapsed_label: str = ""
    overdue_threshold_hours: int | None = None


@dataclass(frozen=True)
class AvailableBedsResult:
    """Result payload for the Leitos Disponíveis view."""

    run_id: int | None
    captured_at: datetime | None
    beds: list[AvailableBedRow]
    unit_options: list[tuple[str, str]]
    situation_options: list[str]
    overdue_total_count: int = 0
    overdue_internal_count: int = 0
    overdue_regulation_count: int = 0


def _normalize_text(value: str) -> str:
    return " ".join(value.strip().upper().split())


def _normalize_ascii_upper(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(without_accents.strip().upper().split())


def _format_overdue_elapsed(elapsed: timedelta, threshold_hours: int) -> str:
    total_minutes = int(elapsed.total_seconds() // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours > threshold_hours:
        return f"{hours}h"
    return f"{hours}h{minutes:02d}"


def evaluate_reservation_overdue(
    *,
    situation_label: str,
    source_movement_at: datetime | None,
    is_divergent: bool,
    now: datetime,
) -> tuple[str | None, str, int | None]:
    """Return overdue classification, compact elapsed label, and hour limit."""
    if is_divergent or source_movement_at is None:
        return None, "", None
    rule = OVERDUE_THRESHOLDS_HOURS.get(_normalize_ascii_upper(situation_label))
    if rule is None:
        return None, "", None
    kind, threshold_hours = rule
    elapsed = now - source_movement_at
    if elapsed <= timedelta(hours=threshold_hours):
        return None, "", None
    return kind, _format_overdue_elapsed(elapsed, threshold_hours), threshold_hours


def _effective_operational_status(snapshot: CensusSnapshot) -> str | None:
    """Return effective operational BedStatus, or None if the row is occupied."""
    if snapshot.bed_status != BedStatus.OCCUPIED:
        return snapshot.bed_status
    norm_name = _normalize_text(snapshot.nome)
    for marker, status in _OPERATIONAL_MARKERS:
        if marker in norm_name:
            return status
    return None


def _format_movement(snapshot: CensusSnapshot) -> str:
    """Display localized source_movement_at, or data_movimentacao, or '—'."""
    if snapshot.source_movement_at is not None:
        return timezone.localtime(snapshot.source_movement_at, BAHIA_TZ).strftime(
            "%d/%m/%Y %H:%M"
        )
    fallback = snapshot.data_movimentacao.strip()
    return fallback if fallback else "—"


def _resolve_latest_accepted_census() -> tuple[IngestionRun, datetime] | None:
    """Return the latest accepted ``census_extraction`` run and its instant.

    Walks backward over ``CensusSnapshot.captured_at`` using the existing
    ``census_captured_idx`` index instead of aggregating across the full
    ``IngestionRun``/``CensusSnapshot`` history. Enforces completeness via
    ``validate_snapshot_completeness``, single-run provenance via
    ``resolve_single_census_run``, succeeded ``census_extraction`` status
    without failed ``census_persistence``, and a single capture instant per run.
    """
    failed_persistence = IngestionRunStageMetric.objects.filter(
        run_id=OuterRef("pk"),
        stage_name="census_persistence",
        status="failed",
    )
    cursor: datetime | None = None
    while True:
        ts_qs = CensusSnapshot.objects.all()
        if cursor is not None:
            ts_qs = ts_qs.filter(captured_at__lt=cursor)
        captured_at = (
            ts_qs.order_by("-captured_at")
            .values_list("captured_at", flat=True)
            .first()
        )
        if captured_at is None:
            return None
        cursor = captured_at

        photograph = CensusSnapshot.objects.filter(captured_at=captured_at)
        coverage = validate_snapshot_completeness(photograph)
        if not coverage["accepted"]:
            continue

        run_id = resolve_single_census_run(photograph)
        if run_id is None:
            continue

        run = (
            IngestionRun.objects.filter(
                pk=run_id,
                intent=_CENSUS_EXTRACTION_INTENT,
                status="succeeded",
            )
            .filter(~Exists(failed_persistence))
            .first()
        )
        if run is None:
            continue

        instants = list(
            CensusSnapshot.objects.filter(ingestion_run_id=run.pk)
            .order_by()
            .values_list("captured_at", flat=True)
            .distinct()[:2]
        )
        if instants != [captured_at]:
            continue

        return run, captured_at


def latest_accepted_census_run() -> IngestionRun | None:
    """Return the latest accepted ``census_extraction`` run with snapshots."""
    resolved = _resolve_latest_accepted_census()
    return resolved[0] if resolved is not None else None


def _load_catalog_lookup(
    *, run_id: int, captured_at: datetime
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Load source_code -> stable_keys and clean unit labels in constant queries."""
    catalog_id = (
        OccupancyMeasurement.objects.filter(census_run_id=run_id)
        .values_list("catalog_id", flat=True)
        .first()
    )
    if catalog_id is None:
        local_date = timezone.localtime(captured_at, BAHIA_TZ).date()
        catalog_id = (
            CapacityCatalogVersion.objects.filter(effective_from__lte=local_date)
            .order_by("-effective_from", "-pk")
            .values_list("pk", flat=True)
            .first()
        )
    if catalog_id is None:
        return {}, {}

    memberships = list(
        CapacitySectorMembership.objects.filter(catalog_id=catalog_id)
        .select_related("group")
        .order_by("source_code", "pk")
    )
    code_to_stable_keys: dict[str, list[str]] = defaultdict(list)
    code_to_unit_label: dict[str, str] = {}
    for membership in memberships:
        code = membership.source_code.strip()
        if not code:
            continue
        code_to_stable_keys[code].append(membership.group.stable_key)
        code_to_unit_label.setdefault(
            code,
            (
                membership.source_display_name
                or membership.group.display_name
                or membership.configured_source_name
            ).strip(),
        )
    return dict(code_to_stable_keys), code_to_unit_label


def _representative_key(snapshot: CensusSnapshot) -> tuple[bool, datetime, bool, bool, int]:
    return (
        snapshot.source_movement_at is not None,
        snapshot.source_movement_at or _EPOCH_MIN,
        bool(snapshot.data_movimentacao.strip()),
        bool(snapshot.nome.strip()),
        -snapshot.pk,
    )


def list_available_beds(
    *,
    mode: str | None = None,
    situation: str | None = None,
    unit: str | None = None,
    overdue_only: bool = False,
    now: datetime | None = None,
) -> AvailableBedsResult:
    """List deduplicated non-occupied beds from the latest accepted census run."""
    active_mode = normalize_mode(mode)
    reference_now = now or timezone.now()
    resolved = _resolve_latest_accepted_census()
    if resolved is None:
        return AvailableBedsResult(
            run_id=None,
            captured_at=None,
            beds=[],
            unit_options=[],
            situation_options=[],
        )
    run, captured_at = resolved

    snapshots = list(
        CensusSnapshot.objects.filter(ingestion_run_id=run.pk)
        .only(
            "pk",
            "setor",
            "setor_codigo",
            "leito",
            "nome",
            "data_movimentacao",
            "source_movement_at",
            "bed_status",
        )
        .order_by("pk")
    )
    if not snapshots:
        return AvailableBedsResult(
            run_id=None,
            captured_at=None,
            beds=[],
            unit_options=[],
            situation_options=[],
        )

    code_to_stable_keys, code_to_unit_label = _load_catalog_lookup(
        run_id=run.pk,
        captured_at=captured_at,
    )

    op_rows: dict[tuple[str, str], list[tuple[str, CensusSnapshot]]] = defaultdict(list)
    has_occupied: set[tuple[str, str]] = set()
    for snap in snapshots:
        bed_norm = _normalize_text(snap.leito)
        if not bed_norm:
            continue
        code_clean = snap.setor_codigo.strip()
        setor_clean = snap.setor.strip()
        source_norm = (
            _normalize_text(code_clean)
            if code_clean
            else _normalize_text(setor_clean)
        )
        key = (source_norm, bed_norm)
        effective_status = _effective_operational_status(snap)
        if effective_status is None:
            has_occupied.add(key)
        else:
            op_rows[key].append((effective_status, snap))

    mode_beds: list[AvailableBedRow] = []
    for key, entries in op_rows.items():
        distinct_states = {status for status, _ in entries}
        occupied_conflict = key in has_occupied
        is_divergent = occupied_conflict or len(distinct_states) > 1

        rep = max((snap for _, snap in entries), key=_representative_key)
        code_clean = rep.setor_codigo.strip()
        setor_clean = rep.setor.strip()
        row_mode = classify_sector_mode(
            source_code=code_clean,
            code_to_stable_keys=code_to_stable_keys,
        )
        if row_mode != active_mode:
            continue

        raw_labels = list(
            dict.fromkeys(
                snap.nome.strip() for _, snap in entries if snap.nome.strip()
            )
        )
        if not raw_labels:
            raw_labels = [BedStatus(entries[0][0]).label]

        if not is_divergent or len(raw_labels) == 1:
            situation_label = raw_labels[0]
        else:
            situation_label = " / ".join(raw_labels)

        if occupied_conflict and len(distinct_states) > 1:
            divergence_detail = (
                f"Divergente: linha ocupada e estados ({' / '.join(raw_labels)})"
            )
        elif occupied_conflict:
            divergence_detail = "Divergente: possui linha ocupada no censo"
        elif len(distinct_states) > 1:
            divergence_detail = (
                f"Divergente: estados múltiplos ({' / '.join(raw_labels)})"
            )
        else:
            divergence_detail = ""

        unit_key = code_clean or f"sector:{_normalize_text(setor_clean)}"
        unit_label = (
            code_to_unit_label.get(code_clean)
            or setor_clean
            or code_clean
            or "Unidade não informada"
        )

        overdue_kind, overdue_elapsed_label, overdue_threshold_hours = (
            evaluate_reservation_overdue(
                situation_label=situation_label,
                source_movement_at=rep.source_movement_at,
                is_divergent=is_divergent,
                now=reference_now,
            )
        )

        mode_beds.append(
            AvailableBedRow(
                unit_key=unit_key,
                unit_label=unit_label,
                source_code=code_clean,
                source_name=setor_clean,
                bed=rep.leito.strip(),
                bed_status="divergent" if is_divergent else entries[0][0],
                situation_label=situation_label,
                movement_display=_format_movement(rep),
                is_divergent=is_divergent,
                divergence_detail=divergence_detail,
                mode=row_mode,
                overdue_kind=overdue_kind,
                overdue_elapsed_label=overdue_elapsed_label,
                overdue_threshold_hours=overdue_threshold_hours,
            )
        )

    overdue_internal_count = sum(
        1 for row in mode_beds if row.overdue_kind == OVERDUE_KIND_INTERNAL
    )
    overdue_regulation_count = sum(
        1 for row in mode_beds if row.overdue_kind == OVERDUE_KIND_REGULATION
    )
    overdue_total_count = overdue_internal_count + overdue_regulation_count

    unit_map = {row.unit_key: row.unit_label for row in mode_beds}
    unit_options = sorted(unit_map.items(), key=lambda item: item[1].casefold())
    situation_options = sorted(
        {row.situation_label for row in mode_beds},
        key=lambda label: label.casefold(),
    )

    filtered = mode_beds
    situation_filter = _normalize_text(situation or "")
    if situation_filter:
        filtered = [
            row
            for row in filtered
            if _normalize_text(row.situation_label) == situation_filter
        ]

    unit_filter = (unit or "").strip()
    if unit_filter:
        filtered = [row for row in filtered if row.unit_key == unit_filter]

    if overdue_only:
        filtered = [row for row in filtered if row.overdue_kind is not None]

    filtered.sort(
        key=lambda row: (
            row.unit_label.casefold(),
            natural_bed_key(row.bed),
            row.source_code,
        )
    )

    return AvailableBedsResult(
        run_id=run.pk,
        captured_at=captured_at,
        beds=filtered,
        unit_options=unit_options,
        situation_options=situation_options,
        overdue_total_count=overdue_total_count,
        overdue_internal_count=overdue_internal_count,
        overdue_regulation_count=overdue_regulation_count,
    )
