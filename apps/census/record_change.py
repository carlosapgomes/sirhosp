"""Stage 1 census-driven patient record-change detection."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.db.models import QuerySet

from apps.census.models import BedStatus, CensusSnapshot
from apps.ingestion.models import IngestionRun
from apps.patients.models import Admission, Patient, PatientRecordChangeCase
from apps.patients.record_change import normalize_person_name

logger = logging.getLogger(__name__)

TZ_ADMISSION_IDENTITY = ZoneInfo("America/Bahia")


def _parse_census_admission_local_date(snap: CensusSnapshot) -> date | None:
    """Resolve the ``America/Bahia`` admission local date of a census row."""
    if snap.source_admission_at is not None:
        return snap.source_admission_at.astimezone(TZ_ADMISSION_IDENTITY).date()

    raw = (snap.data_internacao or "").strip()
    if not raw:
        return None

    from apps.census.services import _parse_dt_int

    normalized = _parse_dt_int(raw)
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(normalized, fmt).date()
        except ValueError:
            continue
    return None


def _find_preceding_accepted_snapshots(
    current_run_id: int,
) -> QuerySet[CensusSnapshot] | None:
    """Return snapshots of the latest accepted complete run before ``current_run_id``."""
    from apps.census.services import validate_snapshot_completeness

    candidate_ids = (
        IngestionRun.objects.filter(
            intent="census_extraction",
            status="succeeded",
            pk__lt=current_run_id,
        )
        .order_by("-pk")
        .values_list("pk", flat=True)
    )
    for candidate_id in candidate_ids:
        prev_snaps = CensusSnapshot.objects.filter(ingestion_run_id=candidate_id)
        if validate_snapshot_completeness(prev_snaps)["accepted"]:
            return prev_snaps
    return None


def _deduplicate_current_occupied(
    snapshots: QuerySet[CensusSnapshot],
) -> dict[str, CensusSnapshot]:
    """Deduplicate occupied current rows by prontuario using snapshot priority."""
    by_key: dict[str, CensusSnapshot] = {}
    best_esp: dict[str, str] = {}
    for snap in snapshots.filter(bed_status=BedStatus.OCCUPIED).order_by("-pk"):
        pront = snap.prontuario.strip()
        if not pront:
            continue
        esp = snap.especialidade.strip()
        if pront not in by_key or (esp and not best_esp.get(pront, "")):
            by_key[pront] = snap
            best_esp[pront] = esp
    return by_key


def detect_record_change_candidates(
    *,
    current_snapshots: QuerySet[CensusSnapshot],
    current_run_id: int | None,
    patients_with_open_admissions: set[str],
    patient_by_key: dict[str, Patient] | None = None,
    source_system: str = "tasy",
) -> set[str]:
    """Detect Stage 1 record-change candidates on an accepted complete snapshot.

    Returns the set of ``new_source_key`` values that opened or reused a
    ``pending_confirmation`` ``PatientRecordChangeCase`` and should be
    enqueued with ``PRIORITY_RECORD_CHANGE``.
    """
    if current_run_id is None:
        return set()

    prev_snapshots = _find_preceding_accepted_snapshots(current_run_id)
    if prev_snapshots is None:
        return set()

    prev_occupied_keys: set[str] = set()
    prev_by_bed: dict[tuple[str, str], set[str]] = defaultdict(set)
    for setor, leito, pront in prev_snapshots.filter(
        bed_status=BedStatus.OCCUPIED
    ).values_list("setor", "leito", "prontuario"):
        cleaned_key = (pront or "").strip()
        if not cleaned_key:
            continue
        prev_occupied_keys.add(cleaned_key)
        bed_key = ((setor or "").strip(), (leito or "").strip())
        if bed_key[0] and bed_key[1]:
            prev_by_bed[bed_key].add(cleaned_key)

    current_entries = _deduplicate_current_occupied(current_snapshots)
    current_occupied_keys = set(current_entries.keys())

    # Collect vanished candidate keys for eligible new_keys so we can query
    # old patients and their open admissions in bulk.
    eligible_rows: list[tuple[str, CensusSnapshot, date, str, list[str]]] = []
    all_vanished_keys: set[str] = set()

    for new_key, snap in current_entries.items():
        if new_key in prev_occupied_keys or new_key in patients_with_open_admissions:
            continue
        setor = (snap.setor or "").strip()
        leito = (snap.leito or "").strip()
        norm_new_name = normalize_person_name(snap.nome)
        new_adm_date = _parse_census_admission_local_date(snap)
        if not setor or not leito or not norm_new_name or new_adm_date is None:
            continue

        vanished_in_bed = [
            old_key
            for old_key in prev_by_bed.get((setor, leito), ())
            if old_key != new_key and old_key not in current_occupied_keys
        ]
        if not vanished_in_bed:
            continue

        eligible_rows.append(
            (new_key, snap, new_adm_date, norm_new_name, vanished_in_bed)
        )
        all_vanished_keys.update(vanished_in_bed)

    if not eligible_rows:
        return set()

    old_patients_by_key = {
        p.patient_source_key: p
        for p in Patient.objects.filter(
            source_system=source_system,
            patient_source_key__in=all_vanished_keys,
        )
    }
    open_adms_by_patient: dict[int, list[Admission]] = defaultdict(list)
    for adm in Admission.objects.filter(
        patient_id__in=[p.pk for p in old_patients_by_key.values()],
        discharge_date__isnull=True,
    ).order_by("pk"):
        open_adms_by_patient[adm.patient_id].append(adm)

    proposed: list[tuple[str, Patient, CensusSnapshot, date]] = []
    for new_key, snap, new_adm_date, norm_new_name, vanished_in_bed in eligible_rows:
        matched: list[Patient] = []
        for old_key in vanished_in_bed:
            old_patient = old_patients_by_key.get(old_key)
            if old_patient is None:
                continue
            if normalize_person_name(old_patient.name) != norm_new_name:
                continue
            old_open = open_adms_by_patient.get(old_patient.pk, [])
            if len(old_open) != 1:
                continue
            adm_dt = old_open[0].admission_date
            if adm_dt is None:
                continue
            if adm_dt.astimezone(TZ_ADMISSION_IDENTITY).date() != new_adm_date:
                continue
            matched.append(old_patient)

        if len(matched) == 1:
            proposed.append((new_key, matched[0], snap, new_adm_date))

    if not proposed:
        return set()

    # Fail closed if the same old_patient matches multiple new_keys in one cycle.
    old_pk_counts = Counter(old_p.pk for _, old_p, _, _ in proposed)
    record_change_keys: set[str] = set()

    for new_key, old_patient, snap, new_adm_date in proposed:
        if old_pk_counts[old_patient.pk] != 1:
            continue
        new_patient = patient_by_key.get(new_key) if patient_by_key else None
        existing = PatientRecordChangeCase.objects.filter(
            source_system=source_system,
            old_source_key=old_patient.patient_source_key,
            new_source_key=new_key,
            resolved_at__isnull=True,
        ).first()
        if existing is None:
            PatientRecordChangeCase.objects.create(
                source_system=source_system,
                old_patient=old_patient,
                new_patient=new_patient,
                old_source_key=old_patient.patient_source_key,
                new_source_key=new_key,
                ward=(snap.setor or "").strip(),
                bed=(snap.leito or "").strip(),
                census_admission_date=new_adm_date,
                detected_run_id=current_run_id,
                status=PatientRecordChangeCase.Status.PENDING_CONFIRMATION,
            )
            record_change_keys.add(new_key)
        elif existing.status == PatientRecordChangeCase.Status.PENDING_CONFIRMATION:
            if existing.new_patient_id is None and new_patient is not None:
                existing.new_patient = new_patient
                existing.save(update_fields=["new_patient", "updated_at"])
            record_change_keys.add(new_key)

    return record_change_keys
