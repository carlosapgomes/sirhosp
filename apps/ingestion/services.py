"""Ingestion service: in-memory evolution ingestion with idempotency (Slice S2)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.db import IntegrityError, models, transaction
from django.utils import timezone

from apps.clinical_docs.models import ClinicalEvent
from apps.core.profession_types import to_canonical_profession_type
from apps.ingestion.models import CensusExecutionBatch, IngestionRun
from apps.patients.models import (
    Admission,
    AdmissionSourceAlias,
    Patient,
)
from apps.patients.services import (
    ensure_admission_alias,
    resolve_admission_identity,
    resolve_patient_by_source_key,
)

TZ_INSTITUTIONAL = ZoneInfo("America/Sao_Paulo")

PRIORITY_NORMAL = 0
PRIORITY_NEW_INPATIENT = 10
PRIORITY_RECORD_CHANGE = 20


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


def compute_event_identity_key(evolution: dict[str, Any], *, patient_id: int) -> str:
    """Compute a deterministic identity key for an evolution event.

    Uses patient_id (Django PK, stable even across prontuário reassignments)
    + happened_at + author_name to uniquely identify an event occurrence.
    Does NOT use admission_key (proved volatile across extractions) or
    patient_source_key (can change when TASY reissues prontuários).
    """
    raw = (
        f"{evolution.get('source_system', 'tasy')}"
        f"|{patient_id}"
        f"|{evolution.get('happened_at', '')}"
        f"|{evolution.get('author_name', '')}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_content_hash(content_text: str) -> str:
    """Compute SHA-256 hash of content for revision detection."""
    return hashlib.sha256(content_text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Census-backed admission ward/bed backfill (shared by both workers)
# ---------------------------------------------------------------------------


def backfill_admission_ward_from_census(patient: Patient) -> None:
    """Backfill ward/bed on a patient's active admissions from latest census.

    The admission snapshot extracted by ``path2.py`` does not include
    ward/sector information. This queries the latest occupied ``CensusSnapshot``
    for the patient and updates any active (``discharge_date`` IS NULL)
    admission with the census ward/bed.

    Shared by the legacy (``process_ingestion_runs``) and persistent-session
    (``process_ingestion_runs_persistent_session``) workers so both preserve
    identical admission-enrichment behavior.
    """
    from apps.census.models import CensusSnapshot

    latest_census = (
        CensusSnapshot.objects.filter(
            prontuario=patient.patient_source_key,
            bed_status="occupied",
        )
        .order_by("-captured_at")
        .first()
    )

    if latest_census is None:
        return

    setor = latest_census.setor
    leito = latest_census.leito

    if not setor and not leito:
        return

    active_admissions = Admission.objects.filter(
        patient=patient,
        discharge_date__isnull=True,
    )

    for admission in active_admissions:
        changed = False
        if setor and admission.ward != setor:
            admission.ward = setor
            changed = True
        if leito and admission.bed != leito:
            admission.bed = leito
            changed = True
        if changed:
            admission.save(update_fields=["ward", "bed", "updated_at"])


def _parse_naive_datetime(value: str | None) -> datetime | None:
    """Parse a naive datetime string and localize to institutional TZ."""
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_INSTITUTIONAL)
    return dt


def _upsert_patient(evolution: dict[str, Any], run: IngestionRun) -> Patient:
    """Create or update a Patient from evolution data."""
    source_key = evolution.get("patient_source_key", "")
    source_system = evolution.get("source_system", "tasy")
    new_name = evolution.get("patient_name", "").strip()
    new_name = " ".join(new_name.split())  # collapse whitespace

    patient = resolve_patient_by_source_key(
        source_key,
        source_system=source_system,
    )
    created = False
    if patient is None:
        patient, created = Patient.objects.get_or_create(
            source_system=source_system,
            patient_source_key=source_key,
            defaults={
                "name": new_name,
            },
        )
    if not created and new_name and patient.name != new_name:
        old_name = patient.name
        patient.name = new_name
        patient.save(update_fields=["name", "updated_at"])
        from apps.patients.models import PatientIdentifierHistory

        PatientIdentifierHistory.objects.create(
            patient=patient,
            identifier_type="name",
            old_value=old_name,
            new_value=new_name,
            ingestion_run=run,
        )
    return patient


# Fields that can be updated from demographic data.
# Only non-empty values overwrite existing data.
DEMOGRAPHIC_UPDATE_FIELDS: list[str] = [
    "name",
    "social_name",
    "date_of_birth",
    "gender",
    "gender_identity",
    "mother_name",
    "father_name",
    "race_color",
    "birthplace",
    "nationality",
    "marital_status",
    "education_level",
    "profession",
    "cns",
    "cpf",
    "phone_home",
    "phone_cellular",
    "phone_contact",
    "street",
    "address_number",
    "address_complement",
    "neighborhood",
    "city",
    "state",
    "postal_code",
]


def upsert_patient_demographics(
    *,
    patient_source_key: str,
    source_system: str = "tasy",
    demographics: dict[str, Any],
    run: IngestionRun | None = None,
) -> Patient:
    """Create or update a Patient with full demographic data.

    This is the primary entry point for the demographics extraction pipeline.
    It accepts a flat dict of demographic fields (as produced by the
    extract_patient_demographics script) and upserts them into the Patient
    model.

    Policy:
    - Non-empty values always overwrite existing data.
    - Empty/None values do NOT overwrite existing non-empty data.
    - Changes to identifier fields (cns, cpf, patient_source_key) are
      recorded in PatientIdentifierHistory.

    Args:
        patient_source_key: External patient identifier (prontuário).
        source_system: Origin system identifier.
        demographics: Dict of demographic field values. Keys must match
            Patient model field names. The key 'prontuario' is mapped to
            patient_source_key automatically.
        run: Optional IngestionRun for audit trail.

    Returns:
        The upserted Patient instance.
    """
    from apps.patients.models import PatientIdentifierHistory

    # Map external key names to model field names
    field_map: dict[str, str] = {
        "prontuario": "patient_source_key",
        "nome": "name",
        "nome_social": "social_name",
        "data_nascimento": "date_of_birth",
        "sexo": "gender",
        "genero": "gender_identity",
        "nome_mae": "mother_name",
        "nome_pai": "father_name",
        "raca_cor": "race_color",
        "naturalidade": "birthplace",
        "nacionalidade": "nationality",
        "estado_civil": "marital_status",
        "grau_instrucao": "education_level",
        "profissao": "profession",
        "cns": "cns",
        "cpf": "cpf",
        "fone_residencial": "phone_home",
        "fone_celular": "phone_cellular",
        "fone_recado": "phone_contact",
        "logradouro": "street",
        "numero": "address_number",
        "complemento": "address_complement",
        "bairro": "neighborhood",
        "cidade": "city",
        "uf": "state",
        "cep": "postal_code",
    }

    # Normalize incoming data to model field names
    normalized: dict[str, Any] = {}
    for ext_key, model_field in field_map.items():
        if ext_key in demographics:
            value = demographics[ext_key]
            normalized[model_field] = value

    # Parse date_of_birth from BR format (DD/MM/YYYY) to date
    dob_raw = normalized.get("date_of_birth", "")
    if isinstance(dob_raw, str) and dob_raw:
        try:
            dt = datetime.strptime(dob_raw.strip(), "%d/%m/%Y").date()
            normalized["date_of_birth"] = dt
        except ValueError:
            normalized.pop("date_of_birth", None)
    elif not dob_raw:
        normalized.pop("date_of_birth", None)

    # Clean CPF: remove formatting dots/dashes
    cpf_raw = normalized.get("cpf", "")
    if isinstance(cpf_raw, str) and cpf_raw:
        normalized["cpf"] = re.sub(r"[^0-9]", "", cpf_raw)

    # Clean phone fields: keep only digits
    for phone_field in ("phone_home", "phone_cellular", "phone_contact"):
        phone_raw = normalized.get(phone_field, "")
        if isinstance(phone_raw, str) and phone_raw:
            # Combine DDD + number if both present in demographics
            ddd_key = {
                "phone_home": "ddd_fone_residencial",
                "phone_cellular": "ddd_fone_celular",
                "phone_contact": "ddd_fone_recado",
            }[phone_field]
            ddd = demographics.get(ddd_key, "")
            if ddd and phone_raw:
                full_phone = f"{ddd}{phone_raw}"
                normalized[phone_field] = re.sub(r"[^0-9]", "", full_phone)
            else:
                normalized[phone_field] = re.sub(r"[^0-9]", "", phone_raw)

    # Clean postal_code: keep only digits
    cep_raw = normalized.get("postal_code", "")
    if isinstance(cep_raw, str) and cep_raw:
        normalized["postal_code"] = re.sub(r"[^0-9]", "", cep_raw)

    # Build defaults for get_or_create (only non-empty values)
    defaults: dict[str, Any] = {}
    for field in DEMOGRAPHIC_UPDATE_FIELDS:
        value = normalized.get(field)
        if value is not None and value != "":
            defaults[field] = value

    patient, created = Patient.objects.get_or_create(
        source_system=source_system,
        patient_source_key=patient_source_key,
        defaults=defaults,
    )

    if not created:
        # Update only non-empty fields
        changed_fields: list[str] = []
        identifier_changes: list[tuple[str, str, str]] = []  # (field, old, new)

        for field in DEMOGRAPHIC_UPDATE_FIELDS:
            new_value = normalized.get(field)
            if new_value is None or new_value == "":
                continue
            old_value = getattr(patient, field)
            # For date fields, compare properly
            if field == "date_of_birth" and old_value is None:
                old_value = ""
            if str(old_value) != str(new_value):
                setattr(patient, field, new_value)
                changed_fields.append(field)
                # Track identifier changes for audit
                if field in ("cns", "cpf", "patient_source_key"):
                    identifier_changes.append(
                        (field, str(old_value), str(new_value))
                    )

        if changed_fields:
            patient.save(update_fields=changed_fields + ["updated_at"])

            for field_name, old_val, new_val in identifier_changes:
                PatientIdentifierHistory.objects.create(
                    patient=patient,
                    identifier_type=field_name,
                    old_value=old_val,
                    new_value=new_val,
                    ingestion_run=run,
                )

    return patient


def _upsert_admission(
    evolution: dict[str, Any],
    patient: Patient,
) -> Admission:
    """Create or update an Admission from evolution data."""
    admission_key = evolution.get("admission_key", "")
    source_system = evolution.get("source_system", "tasy")

    admission, created = Admission.objects.get_or_create(
        source_system=source_system,
        source_admission_key=admission_key,
        defaults={
            "patient": patient,
            "ward": evolution.get("ward", ""),
            "bed": evolution.get("bed", ""),
        },
    )
    if not created:
        # Update ward/bed if changed
        changed = False
        ward = evolution.get("ward", "")
        bed = evolution.get("bed", "")
        if ward and admission.ward != ward:
            admission.ward = ward
            changed = True
        if bed and admission.bed != bed:
            admission.bed = bed
            changed = True
        if changed:
            admission.save(update_fields=["ward", "bed", "updated_at"])
    return admission


def _persist_event(
    evolution: dict[str, Any],
    patient: Patient,
    admission: Admission,
    run: IngestionRun,
) -> tuple[ClinicalEvent | None, str]:
    """Persist a single clinical event with dedup.

    Returns (event_or_none, action) where action is
    'created', 'skipped', or 'revised'.
    """
    identity_key = compute_event_identity_key(evolution, patient_id=patient.pk)
    content_text = evolution.get("content_text", "")
    content_hash = compute_content_hash(content_text)

    happened_at = _parse_naive_datetime(evolution.get("happened_at"))
    signed_at = _parse_naive_datetime(evolution.get("signed_at"))
    profession_type = to_canonical_profession_type(
        evolution.get("profession_type", "")
    )

    # Exact duplicate (identity + content already persisted) — skip
    if ClinicalEvent.objects.filter(
        event_identity_key=identity_key,
        content_hash=content_hash,
    ).exists():
        return None, "skipped"

    existing_identity = (
        ClinicalEvent.objects
        .filter(event_identity_key=identity_key)
        .order_by("-happened_at", "-id")
        .first()
    )

    if existing_identity is not None:
        # Same logical event but new content hash — create revision
        try:
            event = ClinicalEvent.objects.create(
                admission=admission,
                patient=patient,
                ingestion_run=run,
                event_identity_key=identity_key,
                content_hash=content_hash,
                happened_at=happened_at or existing_identity.happened_at,
                signed_at=signed_at,
                author_name=evolution.get("author_name", ""),
                profession_type=profession_type,
                content_text=content_text,
                signature_line=evolution.get("signature_line", ""),
                raw_payload_json=evolution,
            )
            return event, "revised"
        except IntegrityError:
            # Concurrent run may have inserted same revision in-between
            if ClinicalEvent.objects.filter(
                event_identity_key=identity_key,
                content_hash=content_hash,
            ).exists():
                return None, "skipped"
            raise

    # New event identity
    try:
        event = ClinicalEvent.objects.create(
            admission=admission,
            patient=patient,
            ingestion_run=run,
            event_identity_key=identity_key,
            content_hash=content_hash,
            happened_at=happened_at or timezone.now(),
            signed_at=signed_at,
            author_name=evolution.get("author_name", ""),
            profession_type=profession_type,
            content_text=content_text,
            signature_line=evolution.get("signature_line", ""),
            raw_payload_json=evolution,
        )
        return event, "created"
    except IntegrityError:
        # Concurrent run may have inserted same new event in-between
        if ClinicalEvent.objects.filter(
            event_identity_key=identity_key,
            content_hash=content_hash,
        ).exists():
            return None, "skipped"
        raise


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def queue_ingestion_run(
    *,
    patient_record: str,
    start_date: str,
    end_date: str,
    intent: str = "",
    admission_id: str = "",
    admission_source_key: str = "",
    batch: CensusExecutionBatch | None = None,
) -> IngestionRun:
    """Create an IngestionRun in queued state for async processing.

    Args:
        patient_record: Patient record identifier (prontuário).
        start_date: Start date in YYYY-MM-DD format.
        end_date: End date in YYYY-MM-DD format.
        intent: Operational intent metadata (optional).
        admission_id: Local admission identifier (optional).
        admission_source_key: Source admission identifier (optional).
        batch: Optional CensusExecutionBatch to link this run to.

    Returns:
        IngestionRun instance with status=queued.
    """
    parameters = {
        "patient_record": patient_record,
        "start_date": start_date,
        "end_date": end_date,
    }

    if intent:
        parameters["intent"] = intent
    if admission_id:
        parameters["admission_id"] = admission_id
    if admission_source_key:
        parameters["admission_source_key"] = admission_source_key

    return IngestionRun.objects.create(
        status="queued",
        intent=intent,
        parameters_json=parameters,
        batch=batch,
    )


def _queue_patient_intent_run(
    *,
    patient_record: str,
    intent: str,
    batch: CensusExecutionBatch | None = None,
    priority: int = PRIORITY_NORMAL,
) -> IngestionRun:
    """Upgrade matching queued runs with lower priority and enqueue a new run."""
    if patient_record:
        IngestionRun.objects.filter(
            status="queued",
            intent=intent,
            parameters_json__patient_record=patient_record,
            priority__lt=priority,
        ).update(priority=priority)

    return IngestionRun.objects.create(
        status="queued",
        intent=intent,
        priority=priority,
        parameters_json={
            "patient_record": patient_record,
            "intent": intent,
        },
        batch=batch,
    )


def queue_admissions_only_run(
    *,
    patient_record: str,
    batch: CensusExecutionBatch | None = None,
    priority: int = PRIORITY_NORMAL,
) -> IngestionRun:
    """Create an IngestionRun for admissions-only synchronization.

    The worker will capture the admissions snapshot without extracting
    evolutions. Used as the first step for the admission-first flow
    when a patient is not found locally.

    Args:
        patient_record: Patient record identifier (prontuário).
        batch: Optional CensusExecutionBatch to link this run to.
        priority: Queue scheduling priority (upgrades any matching queued run
            with a lower priority).

    Returns:
        IngestionRun instance with status=queued and intent='admissions_only'.
    """
    return _queue_patient_intent_run(
        patient_record=patient_record,
        intent="admissions_only",
        batch=batch,
        priority=priority,
    )


def queue_demographics_only_run(
    *,
    patient_record: str,
    batch: CensusExecutionBatch | None = None,
    priority: int = PRIORITY_NORMAL,
) -> IngestionRun:
    """Create an IngestionRun for demographics-only extraction.

    The worker will execute the demographics Playwright script and
    persist the extracted data via upsert_patient_demographics().

    Args:
        patient_record: Patient record identifier (prontuário).
        batch: Optional CensusExecutionBatch to link this run to.
        priority: Queue scheduling priority (upgrades any matching queued run
            with a lower priority).

    Returns:
        IngestionRun instance with status=queued and intent='demographics_only'.
    """
    return _queue_patient_intent_run(
        patient_record=patient_record,
        intent="demographics_only",
        batch=batch,
        priority=priority,
    )


_AUTOMATIC_FULL_SYNC_GUARD = timedelta(minutes=60)
"""Fixed cross-run deferral after a terminal targeted failure (HTEFS-S4).

Upper bound is fixed (never exponential, never extended by re-enqueues);
the intra-run retry of each worker stays ~+60 seconds (run_lifecycle).
"""

_GUARD_TARGETED_INTENTS = ("full_sync", "full_admission_sync")


def _latest_terminal_targeted_run(admission_id: str) -> IngestionRun | None:
    """Latest terminal targeted sync result for ONE admission.

    Terminal means status ``succeeded``/``failed`` with a non-null
    ``finished_at``; ordering is by finish time with the PK as the
    deterministic tie-break. Queued/running rows and terminal-status rows
    without ``finished_at`` never become the guard input.
    """
    return (
        IngestionRun.objects.filter(
            intent__in=_GUARD_TARGETED_INTENTS,
            status__in=["succeeded", "failed"],
            finished_at__isnull=False,
            parameters_json__admission_id=admission_id,
        )
        .order_by("-finished_at", "-pk")
        .first()
    )


def _automatic_full_sync_not_before(
    latest_terminal: IngestionRun | None,
) -> datetime | None:
    """Fixed guard deadline derived only from the terminal failure.

    A recent failure defers the automatic follow-up to
    ``finished_at + 60 minutes``; an expired failure or a latest success
    returns ``None`` (immediately eligible). The deadline is never
    computed from the current time and never extended.
    """
    if latest_terminal is None or latest_terminal.status != "failed":
        return None
    finished_at = latest_terminal.finished_at
    if finished_at is None:
        return None
    not_before = finished_at + _AUTOMATIC_FULL_SYNC_GUARD
    if not_before <= timezone.now():
        return None
    return not_before


def enqueue_most_recent_admission_full_sync(
    patient: Patient,
    *,
    batch: CensusExecutionBatch | None = None,
) -> IngestionRun | None:
    """Enqueue a ``full_sync`` run for the patient's most recent admission.

    Shared by the current (``process_ingestion_runs``) and persistent-session
    (``process_ingestion_runs_persistent_session``) workers so both enqueue the
    same follow-up with equivalent parameters and batch relationship.

    HTEFS-S4: when the latest terminal targeted result of this admission is a
    failure younger than the fixed 60-minute guard, the run is still created
    (same batch, same parameters) but with ``next_retry_at`` at that failure's
    deadline, so the existing worker eligibility filter defers it without
    losing the follow-up. The manual ``full_admission_sync`` path (views) does
    not go through this helper and stays immediate.

    Returns the created ``IngestionRun``, or ``None`` when the patient has no
    admission (no full-sync work to schedule).
    """
    latest = (
        Admission.objects.filter(patient=patient)
        .order_by("-admission_date")
        .first()
    )
    if latest is None:
        return None

    if latest.discharge_date:
        end_date = latest.discharge_date.strftime("%Y-%m-%d")
    else:
        end_date = timezone.now().strftime("%Y-%m-%d")

    not_before = _automatic_full_sync_not_before(
        _latest_terminal_targeted_run(str(latest.pk))
    )

    return IngestionRun.objects.create(
        status="queued",
        intent="full_sync",
        batch=batch,
        next_retry_at=not_before,
        parameters_json={
            "patient_record": patient.patient_source_key,
            "admission_id": str(latest.pk),
            "admission_source_key": latest.source_admission_key,
            "start_date": latest.admission_date.strftime("%Y-%m-%d")
            if latest.admission_date
            else "",
            "end_date": end_date,
            "intent": "full_sync",
        },
    )


def find_active_full_admission_sync_run(
    *,
    patient_record: str,
    admission_id: str,
) -> IngestionRun | None:
    """Return active full-admission-sync run for the same admission, if any."""
    patient_record = patient_record.strip()
    admission_id = admission_id.strip()

    if not patient_record or not admission_id:
        return None

    return (
        IngestionRun.objects.filter(
            status__in=["queued", "running"],
            intent="full_admission_sync",
            parameters_json__patient_record=patient_record,
            parameters_json__admission_id=admission_id,
        )
        .order_by("-queued_at", "-started_at")
        .first()
    )


def get_admission_sync_context(admission: Admission) -> dict[str, Any]:
    """Build UI context for sync CTA state on the admission page."""
    active_run = find_active_full_admission_sync_run(
        patient_record=admission.patient.patient_source_key,
        admission_id=str(admission.pk),
    )

    if active_run is None:
        return {
            "is_processing": False,
            "latest_run_id": None,
            "badge_label": "",
        }

    return {
        "is_processing": True,
        "latest_run_id": active_run.pk,
        "badge_label": "Sincronização em andamento",
    }


def ingest_evolution(
    evolutions: list[dict[str, Any]],
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ingest a batch of evolution dicts into the canonical model.

    Returns dict with:
        run: IngestionRun instance
        events_created: list of newly created ClinicalEvent
        created: count of created events
        skipped: count of skipped (duplicate) events
        revised: count of revised events
    """
    run = IngestionRun.objects.create(
        status="running",
        parameters_json=parameters or {},
    )

    events_created: list[ClinicalEvent] = []
    created = 0
    skipped = 0
    revised = 0

    try:
        for evo in evolutions:
            with transaction.atomic():
                patient = _upsert_patient(evo, run)
                admission = _upsert_admission(evo, patient)
                event, action = _persist_event(evo, patient, admission, run)

                if action == "created":
                    assert event is not None
                    events_created.append(event)
                    created += 1
                elif action == "skipped":
                    skipped += 1
                elif action == "revised":
                    assert event is not None
                    events_created.append(event)
                    revised += 1

        run.events_processed = len(evolutions)
        run.events_created = created
        run.events_skipped = skipped
        run.events_revised = revised
        run.status = "succeeded"
        run.finished_at = timezone.now()
        run.save()

    except Exception as exc:
        run.status = "failed"
        run.error_message = str(exc)
        run.finished_at = timezone.now()
        run.save()

    return {
        "run": run,
        "events_created": events_created,
        "created": created,
        "skipped": skipped,
        "revised": revised,
    }


# ---------------------------------------------------------------------------
# S2 - Upsert de snapshot de internações com período
# ---------------------------------------------------------------------------


def _period_set_has_pending_items(admission_ids: list[int]) -> bool:
    """Return True when any candidate admission carries pending items.

    Local import: ``apps.pending_items`` depends on patients/ingestion
    models, so a module-level import would cycle.
    """
    from apps.pending_items.models import PendingItem

    return PendingItem.objects.filter(
        admission_id__in=admission_ids
    ).exists()


def _consolidate_period_duplicates(
    patient: Patient,
    admission_date: datetime | None,
    discharge_date: datetime | None,
    source_system: str,
) -> tuple[int, list[int]] | None:
    """Merge duplicate admissions for the same patient+period into one canonical.

    Canonical selection rules:
      1. Highest event_count (via reverse FK relation).
      2. Tie-break: lowest id.

    Side effects:
      - Re-points ClinicalEvent.admission from duplicates to canonical.
      - Re-points AdmissionSourceAlias rows of duplicates to the canonical
        admission and records each deleted row's own external key as an alias
        of the canonical admission, so identity signals survive the delete.
      - Deletes non-canonical duplicate admissions.

    Returns:
      ``(canonical_id, deleted_ids)`` when consolidation merged duplicates,
      or ``None`` when nothing was deleted.
    """
    if admission_date is None:
        return None

    period_filter: dict[str, Any] = {
        "patient": patient,
        "source_system": source_system,
        "admission_date__date": admission_date.date(),
    }
    if discharge_date is not None:
        period_filter["discharge_date__date"] = discharge_date.date()
    else:
        period_filter["discharge_date__isnull"] = True

    duplicates = list(Admission.objects.filter(**period_filter))
    if len(duplicates) <= 1:
        return None

    # Annotate event counts and pick canonical
    event_counts = {
        adm.id: ClinicalEvent.objects.filter(admission=adm).count()
        for adm in duplicates
    }
    # Sort: highest event_count first, then lowest id
    duplicates.sort(key=lambda a: (-event_counts[a.id], a.id))
    canonical = duplicates[0]
    non_canonical = duplicates[1:]

    non_canonical_ids = [a.id for a in non_canonical]
    if not non_canonical_ids:
        return None

    with transaction.atomic():
        # PEND-S1 guard (D6): a candidate set carrying pending items is
        # never consolidated by this legacy path; the canonical
        # confirmation/merge flow owns the resolution instead.
        if _period_set_has_pending_items(
            [canonical.id, *non_canonical_ids]
        ):
            return None

        # Re-point events from non-canonical to canonical
        ClinicalEvent.objects.filter(
            admission_id__in=non_canonical_ids
        ).update(admission_id=canonical.id)

        # Identity signals must survive the delete below (RPSA-S1): a plain
        # repoint cannot collide because (source_system, alias_key) is
        # globally unique, and canonical's own key can never be an alias of a
        # duplicate (uq_adm_src forbids shared current keys).
        AdmissionSourceAlias.objects.filter(
            admission_id__in=non_canonical_ids
        ).update(admission=canonical)
        for duplicate in non_canonical:
            if duplicate.source_admission_key:
                ensure_admission_alias(
                    admission=canonical,
                    source_system=duplicate.source_system,
                    alias_key=duplicate.source_admission_key,
                )

        # Remove duplicate admissions
        Admission.objects.filter(id__in=non_canonical_ids).delete()
    return canonical.id, non_canonical_ids


_SOURCE_SYSTEM_CONFLICT_MESSAGE = (
    "source_system conflicts with the target patient's source system"
)


class StaleSnapshotIdentity(Exception):
    """Snapshot identity changed between resolution and the row lock.

    Raised when the admission resolved before the lock was merged,
    repointed to another patient, or changed period before the lock
    was acquired — or when re-resolution under the lock no longer
    yields the same canonical row. The item transaction aborts and the
    failure propagates to the caller (PEND-S2, D5).
    """


def _lock_and_revalidate_admission(
    *,
    patient: Patient,
    source_system: str,
    source_admission_key: str,
    admission_start: datetime | None,
    admission_end: datetime | None,
    observed: Admission,
) -> Admission:
    """Lock one resolved admission and revalidate identity under it.

    Must run inside the item transaction. Returns the locked row when
    the pre-lock resolution still holds (same canonical row, same
    patient, same period); otherwise raises :class:`StaleSnapshotIdentity`
    and nothing is written through the stale object. Messages are
    deliberately generic and carry no identifiers.
    """
    try:
        locked = Admission.all_objects.select_for_update().get(
            pk=observed.pk
        )
    except Admission.DoesNotExist:
        raise StaleSnapshotIdentity(
            "admission changed between identity resolution and lock"
        ) from None
    if locked.merged_into_id is not None:
        raise StaleSnapshotIdentity(
            "admission was merged between identity resolution and lock"
        )
    if locked.patient_id != patient.pk:
        raise StaleSnapshotIdentity(
            "admission patient changed between identity resolution and lock"
        )
    if (
        locked.admission_date != observed.admission_date
        or locked.discharge_date != observed.discharge_date
    ):
        raise StaleSnapshotIdentity(
            "admission period changed between identity resolution and lock"
        )
    fresh = resolve_admission_identity(
        patient=patient,
        source_system=source_system,
        source_admission_key=source_admission_key,
        admission_start=admission_start,
        admission_end=admission_end,
    )
    if (
        fresh.ambiguous
        or fresh.admission is None
        or fresh.admission.pk != locked.pk
    ):
        raise StaleSnapshotIdentity(
            "admission identity changed between resolution and lock"
        )
    return locked


def upsert_admission_snapshot(
    patient: Patient,
    admissions_snapshot: list[dict[str, Any]],
    *,
    source_system: str | None = None,
) -> dict[str, Any]:
    """Upsert a list of admission snapshots for a patient.

    Accepts admission period fields (`admission_start`, `admission_end`)
    when available.

    Source-system invariant: ``patient.source_system`` is authoritative. The
    optional ``source_system`` argument is compatibility/validation input
    only and must be absent (``None``) or equal to ``patient.source_system``;
    a divergent argument raises a sanitized ``ValueError``. Each snapshot
    item's ``source_system`` metadata must be absent, ``None``, an empty
    string, or a string equal to the Patient source; a conflicting string or
    a non-string value raises a sanitized ``ValueError``. All argument and
    item validation runs before any Admission lookup, create, update, or
    consolidation, so a later invalid item cannot leave earlier Admissions
    partially written.

    Policy for ward/bed:
    - Non-empty values always update.
    - Empty values never overwrite existing non-empty values.

    Args:
        patient: Patient instance to link admissions to; its ``source_system``
          is the sole source authority for this operation.
        admissions_snapshot: List of admission dicts with fields:
            - admission_key: External admission identifier (required).
            - admission_start: Admission start datetime string (required).
            - admission_end: Admission end datetime string (optional).
            - ward: Ward name (optional, may be empty string).
            - bed: Bed identifier (optional, may be empty string).
            - source_system: Optional; must be absent/empty or a string equal
              to ``patient.source_system``.
        source_system: Compatibility/validation input only. ``None`` uses the
          Patient source; a value equal to the Patient source is accepted; any
          other non-empty value raises ``ValueError``.

    Returns:
        dict with "created" (int), "updated" (int), "ambiguous" (int), and
        "matched_admission_ids" (sorted unique list[int] of canonical
        Admission PKs created or matched). Ambiguous items fail closed: no
        admission is created or changed for them.

    Transactional boundary (PEND-S2, D5): each item/admission persists
    in its own transaction — resolved identity revalidated under the
    Admission lock, then fields, alias, exit close with its revisions,
    and that item's consolidation together. A failure undoes the whole
    item and propagates to the caller; earlier items stay committed and
    later items are not processed in that call. The list as a whole is
    deliberately NOT atomic, and no reconciliation audit is written by
    this writer.
    """
    authoritative_source = patient.source_system

    # The Patient is authoritative. The optional argument may only confirm the
    # Patient source; a divergent value is rejected before any Admission work.
    if source_system and source_system != authoritative_source:
        raise ValueError(_SOURCE_SYSTEM_CONFLICT_MESSAGE)

    # Pre-validate the whole snapshot before mutating any Admission so a
    # conflict in a later item cannot leave earlier rows partially written.
    # Errors are deliberately generic and contain no identifiers or input data.
    for item in admissions_snapshot:
        item_source = item.get("source_system")
        if item_source is None:
            continue
        if not isinstance(item_source, str):
            raise ValueError(_SOURCE_SYSTEM_CONFLICT_MESSAGE)
        item_source = item_source.strip()
        if item_source and item_source != authoritative_source:
            raise ValueError(_SOURCE_SYSTEM_CONFLICT_MESSAGE)

    created = 0
    updated = 0
    ambiguous = 0
    matched_ids: set[int] = set()

    for item in admissions_snapshot:
        admission_key = item.get("admission_key", "")

        admission_date = _parse_naive_datetime(item.get("admission_start"))
        discharge_date = _parse_naive_datetime(item.get("admission_end"))
        ward = item.get("ward", "") or ""
        bed = item.get("bed", "") or ""

        # --- Reconciliation (RPSA-S1): layered identity, fail closed ---
        match = resolve_admission_identity(
            patient=patient,
            source_system=authoritative_source,
            source_admission_key=admission_key,
            admission_start=admission_date,
            admission_end=discharge_date,
        )

        if match.ambiguous:
            # Multiple same-day candidates: change nothing and skip the
            # legacy duplicate consolidation so ambiguity never mutates data.
            ambiguous += 1
            continue

        # PEND-S2 (D5): one transaction per item/admission. Any failure
        # below undoes the whole item and propagates, preserving
        # earlier committed items and skipping the later ones.
        with transaction.atomic():
            if match.admission is None:
                admission = Admission.objects.create(
                    patient=patient,
                    source_system=authoritative_source,
                    source_admission_key=admission_key,
                    admission_date=admission_date,
                    discharge_date=discharge_date,
                    ward=ward,
                    bed=bed,
                )
                created += 1
            else:
                admission = _lock_and_revalidate_admission(
                    patient=patient,
                    source_system=authoritative_source,
                    source_admission_key=admission_key,
                    admission_start=admission_date,
                    admission_end=discharge_date,
                    observed=match.admission,
                )
                # Update mutable fields only when new values are non-empty
                changed = False

                if (
                    admission_date is not None
                    and admission.admission_date != admission_date
                ):
                    admission.admission_date = admission_date
                    changed = True
                if (
                    discharge_date is not None
                    and admission.discharge_date != discharge_date
                ):
                    admission.discharge_date = discharge_date
                    changed = True
                # ward/bed: only update with non-empty values
                if ward and admission.ward != ward:
                    admission.ward = ward
                    changed = True
                if bed and admission.bed != bed:
                    admission.bed = bed
                    changed = True

                if changed:
                    admission.save(
                        update_fields=[
                            "admission_date",
                            "discharge_date",
                            "ward",
                            "bed",
                            "updated_at",
                        ]
                    )
                    updated += 1

            matched_ids.add(admission.pk)

            # Every observed external key is preserved as an alias of the
            # canonical admission (idempotent for the current key).
            ensure_admission_alias(
                admission=admission,
                source_system=authoritative_source,
                alias_key=admission_key,
            )

            # The resultant closed state ends still-active pending items
            # in this same item transaction (PEND-S2, D5). Local import:
            # pending_items builds on patients/ingestion models.
            if admission.discharge_date is not None:
                from apps.pending_items.services import (  # noqa: PLC0415
                    close_pending_items_for_confirmed_exit,
                )

                close_pending_items_for_confirmed_exit(admission=admission)

            # --- Consolidation (S2, legacy): merge duplicates for period ---
            consolidated = _consolidate_period_duplicates(
                patient,
                admission_date,
                discharge_date,
                authoritative_source,
            )
            if consolidated is not None:
                canonical_id, deleted_ids = consolidated
                matched_ids.difference_update(deleted_ids)
                matched_ids.add(canonical_id)

    return {
        "created": created,
        "updated": updated,
        "ambiguous": ambiguous,
        "matched_admission_ids": sorted(matched_ids),
    }


def persist_admissions_snapshot(
    *,
    patient_source_key: str,
    admissions_snapshot: list[dict[str, Any]],
    source_system: str = "tasy",
) -> tuple[Patient, dict[str, Any]]:
    """Persist a patient and admissions snapshot through canonical services.

    Shared by the current and persistent-session workers' admissions capture
    so both produce identical clinical effects: a ``Patient`` row, ``Admission``
    rows via :func:`upsert_admission_snapshot`, and ward/bed backfill via
    :func:`backfill_admission_ward_from_census`. Source extraction
    (extractor/adapter) stays OUTSIDE this boundary — callers pass the
    already-captured snapshot.

    Counter provenance:
    - ``seen`` comes from the captured snapshot length
      (``len(admissions_snapshot)``).
    - ``created`` and ``updated`` come from the database upsert outcomes
      returned by :func:`upsert_admission_snapshot`.
    - ``ambiguous`` counts snapshot items the identity resolver could not
      disambiguate; those items fail closed (no admission created or
      changed for them).
    - ``matched_admission_ids`` lists sorted unique canonical ``Admission``
      PKs created or matched during the snapshot (zero PHI).

    A ``Patient`` is always created (even for an empty snapshot) for
    traceability, matching the existing current-worker behavior.

    Returns:
        ``(patient, metrics)`` where ``metrics`` contains ``seen``,
        ``created``, ``updated``, ``ambiguous``, and
        ``matched_admission_ids``.
    """
    patient, _ = Patient.objects.get_or_create(
        source_system=source_system,
        patient_source_key=patient_source_key,
        defaults={"name": ""},
    )
    adm_metrics: dict[str, Any] = {
        "seen": len(admissions_snapshot),
        "created": 0,
        "updated": 0,
        "ambiguous": 0,
        "matched_admission_ids": [],
    }
    if admissions_snapshot:
        upsert_result = upsert_admission_snapshot(
            patient=patient,
            admissions_snapshot=admissions_snapshot,
            source_system=source_system,
        )
        adm_metrics["created"] = upsert_result.get("created", 0)
        adm_metrics["updated"] = upsert_result.get("updated", 0)
        adm_metrics["ambiguous"] = upsert_result.get("ambiguous", 0)
        adm_metrics["matched_admission_ids"] = list(
            upsert_result.get("matched_admission_ids", [])
        )
        backfill_admission_ward_from_census(patient)
    return patient, adm_metrics


def admissions_capture_stage_details(
    adm_metrics: dict[str, Any],
) -> dict[str, list[int]]:
    """Build identity-free stage details carrying structural admission PKs."""
    matched_ids = adm_metrics.get("matched_admission_ids")
    if not isinstance(matched_ids, list):
        return {}
    return {
        "matched_admission_ids": sorted(
            {
                pk
                for pk in matched_ids
                if isinstance(pk, int) and not isinstance(pk, bool)
            }
        )
    }


# ---------------------------------------------------------------------------
# S2 - Fallback determinístico de associação evento -> internação
# ---------------------------------------------------------------------------


def resolve_admission_for_event(
    *,  # keyword-only
    admission_key: str,
    happened_at: datetime,
    patient: Patient | None,
) -> Admission:
    """Resolve the correct Admission for a clinical event.

    Resolution order:
    1. Direct match by admission_key (if valid/non-empty).
    2. Fallback by period: happened_at within [admission_date, discharge_date].
       If multiple matches, pick the admission with the latest admission_date.
    3. No period match: pick the nearest previous admission_date.
       If none exists, pick the nearest posterior admission_date.
    4. Final tiebreaker: source_admission_key ascending (lexicographic).

    Args:
        admission_key: The admission_key from the event (may be empty/invalid).
        happened_at: The datetime when the event occurred.
        patient: Patient instance to scope the search (required).

    Returns:
        The matched Admission instance.

    Raises:
        ValueError: If patient is None.
        Admission.DoesNotExist: If the patient has no admissions at all.
    """
    if patient is None:
        raise ValueError("patient is required to resolve admission")

    # 1. Direct match by admission_key
    if admission_key and admission_key.strip():
        admission = Admission.objects.filter(
            patient=patient,
            source_admission_key=admission_key.strip(),
        ).first()
        if admission is not None:
            return admission

    # 2. Fallback by period:
    # admission_date <= happened_at AND (discharge_date is null OR discharge_date >= happened_at)
    period_matches = list(
        Admission.objects.filter(patient=patient)
        .filter(
            models.Q(admission_date__lte=happened_at)
            & (
                models.Q(discharge_date__isnull=True)
                | models.Q(discharge_date__gte=happened_at)
            )
        )
        .order_by("-admission_date", "source_admission_key")
    )

    if period_matches:
        # Already sorted by -admission_date, then source_admission_key ascending
        return period_matches[0]

    # 3a. No period match: nearest previous (admission_date < happened_at)
    previous_admissions = list(
        Admission.objects.filter(patient=patient, admission_date__lt=happened_at)
        .order_by("-admission_date", "source_admission_key")
    )
    if previous_admissions:
        return previous_admissions[0]

    # 3b. No previous: nearest posterior (admission_date > happened_at)
    posterior_admissions = list(
        Admission.objects.filter(patient=patient, admission_date__gt=happened_at)
        .order_by("admission_date", "source_admission_key")
    )
    if posterior_admissions:
        return posterior_admissions[0]

    # 4. Final fallback: any admission (sorted by source_admission_key ascending)
    fallback = Admission.objects.filter(patient=patient).order_by(
        "source_admission_key"
    ).first()
    if fallback is not None:
        return fallback

    # No admissions at all for this patient
    raise Admission.DoesNotExist(
        f"No admission found for patient {patient.patient_source_key}"
    )
