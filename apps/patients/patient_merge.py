"""Hardened patient merge and structural rollback (patient-record-change-continuity).

Enforces an exhaustive runtime reverse-FK registry on ``Patient``, locks both
patients in deterministic primary-key order inside ``transaction.atomic()``,
deduplicates ``PatientMovement`` on ``(movement_date, sector)``, preserves
``PatientIdentifierHistory`` and ``PatientSourceAlias``, gap-fills empty
demographic fields on ``keep``, optionally consolidates matching same-date open
admissions keeping the older PK canonical, cancels queued ingestion runs for
the superseded key, and writes a structural-only ``PatientMergeOperation``
supporting atomic rollback (refusing on post-merge drift).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from datetime import timezone as dt_timezone
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from apps.census.models import PatientMovement
from apps.patients.admission_merge import (
    AdmissionSourceConfirmation,
    MergeRollbackBlocked,
    SourceEpisode,
    merge_admissions,
    rollback_admission_merge,
    source_confirmation_fingerprint,
)
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    Patient,
    PatientIdentifierHistory,
    PatientMergeOperation,
    PatientRecordChangeCase,
    PatientSourceAlias,
)

if TYPE_CHECKING:
    from apps.ingestion.models import IngestionRun

logger = logging.getLogger(__name__)

TZ_ADMISSION_IDENTITY = ZoneInfo("America/Bahia")

DISPOSITION_REPOINT = "repoint"
DISPOSITION_DEDUP_REPOINT = "deduplicate-and-repoint"
DISPOSITION_NULLIFY_ON_DELETE = "nullify-on-delete"

_DEMOGRAPHIC_FIELDS: tuple[str, ...] = (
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
)

_RELATION_DISPOSITIONS: dict[str, tuple[str, str]] = {
    "admissions": (
        DISPOSITION_REPOINT,
        "Admissions (including merged_into rows via all_objects) follow keep.",
    ),
    "events": (
        DISPOSITION_REPOINT,
        "Clinical events follow the surviving patient.",
    ),
    "movements": (
        DISPOSITION_DEDUP_REPOINT,
        "Movements deduplicate on (movement_date, sector), preserve non-null "
        "source_movement_at, repoint remaining rows, and recalculate sequence.",
    ),
    "id_history": (
        DISPOSITION_REPOINT,
        "Append-only identifier history moves to the surviving patient.",
    ),
    "source_aliases": (
        DISPOSITION_REPOINT,
        "Existing source aliases move to keep; merge key becomes an alias.",
    ),
    "record_change_cases_as_old": (
        DISPOSITION_NULLIFY_ON_DELETE,
        "SET_NULL preserves audit case rows when superseded patient is deleted.",
    ),
    "record_change_cases_as_new": (
        DISPOSITION_NULLIFY_ON_DELETE,
        "SET_NULL preserves audit case rows if patient is later deleted.",
    ),
}


class PatientMergeError(Exception):
    """Base error for hardened patient merge and rollback."""


class UnhandledPatientRelation(PatientMergeError):
    """Runtime Patient._meta.related_objects exposes an unclassified FK."""


class PatientMergeStateError(PatientMergeError):
    """Patients cannot be merged in their current state."""


class PatientMergeRollbackBlocked(PatientMergeError):
    """Post-merge state drifted from the recorded operation boundary."""


@dataclass(frozen=True)
class PatientRelationDisposition:
    """Explicit disposition for one concrete reverse relation on Patient."""

    accessor: str
    disposition: str
    reason: str
    field_name: str


@dataclass(frozen=True)
class PatientMergeResult:
    """Structural outcome of a hardened patient merge."""

    operation_uuid: uuid.UUID
    keep_patient_id: int
    merged_patient_id: int
    admissions_moved: int
    events_moved: int
    movements_moved: int
    movements_deduplicated: int
    admission_merge_operation_uuid: uuid.UUID | None
    cancelled_runs: int


@dataclass(frozen=True)
class PatientMergeRollbackResult:
    """Structural outcome of a patient merge rollback."""

    operation_uuid: uuid.UUID
    keep_patient_id: int
    restored_patient_id: int
    reverted_relations: dict[str, int]


def _is_concrete_fk_relation(relation: Any) -> bool:
    if getattr(relation, "many_to_many", False):
        return False
    field = getattr(relation, "field", None)
    if field is not None and not getattr(field, "concrete", True):
        return False
    return True


def _runtime_relations() -> dict[str, Any]:
    relations: dict[str, Any] = {}
    for relation in Patient._meta.related_objects:
        if not _is_concrete_fk_relation(relation):
            continue
        accessor = relation.get_accessor_name()
        if accessor:
            relations[accessor] = relation
    return relations


def _disposition_for(accessor: str) -> tuple[str, str]:
    try:
        return _RELATION_DISPOSITIONS[accessor]
    except KeyError:
        raise UnhandledPatientRelation(
            "Patient has a reverse relation without an explicit merge "
            f"disposition ({accessor!r}); refusing to merge."
        ) from None


def build_relation_registry() -> dict[str, PatientRelationDisposition]:
    """Derive and verify the exhaustive reverse-FK registry at runtime."""
    registry: dict[str, PatientRelationDisposition] = {}
    for accessor, relation in _runtime_relations().items():
        disposition, reason = _disposition_for(accessor)
        field = getattr(relation, "field", None)
        field_name = getattr(field, "name", "patient") if field is not None else "patient"
        registry[accessor] = PatientRelationDisposition(
            accessor=accessor,
            disposition=disposition,
            reason=reason,
            field_name=field_name,
        )
    return registry


def _is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def _demographics_hash(patient: Patient) -> str:
    """Structural SHA-256 of demographic fields (no PHI stored in audit)."""
    snapshot: dict[str, str] = {}
    for field in _DEMOGRAPHIC_FIELDS:
        val = getattr(patient, field)
        if isinstance(val, date):
            snapshot[field] = val.isoformat()
        elif val is None:
            snapshot[field] = ""
        else:
            snapshot[field] = str(val)
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt_timezone.utc).isoformat()


def _recalc_sequences(patient: Patient) -> list[PatientMovement]:
    movements = list(
        PatientMovement.objects.filter(patient=patient).order_by(
            "movement_date", "first_seen_at", "pk"
        )
    )
    for idx, movement in enumerate(movements):
        if movement.sequence != idx:
            movement.sequence = idx
            movement.save(update_fields=["sequence"])
    return movements


def _transfer_and_deduplicate_movements(
    *,
    keep: Patient,
    merge: Patient,
) -> tuple[dict[str, Any], int, int]:
    all_movements = list(
        PatientMovement.objects.select_for_update()
        .filter(patient_id__in=[keep.pk, merge.pk])
        .order_by("pk")
    )
    prior_sequences = {str(m.pk): m.sequence for m in all_movements}

    keep_by_key: dict[tuple[date, str], PatientMovement] = {}
    merge_rows: list[PatientMovement] = []
    for movement in all_movements:
        if movement.patient_id == keep.pk:
            keep_by_key[(movement.movement_date, movement.sector)] = movement
        else:
            merge_rows.append(movement)

    moved_ids: list[int] = []
    updated_source_movement_at_ids: list[int] = []
    deduplicated_deleted: list[dict[str, Any]] = []

    for movement in merge_rows:
        key = (movement.movement_date, movement.sector)
        existing_keep = keep_by_key.get(key)
        if existing_keep is not None:
            if (
                existing_keep.source_movement_at is None
                and movement.source_movement_at is not None
            ):
                existing_keep.source_movement_at = movement.source_movement_at
                existing_keep.save(update_fields=["source_movement_at", "updated_at"])
                updated_source_movement_at_ids.append(existing_keep.pk)
            deduplicated_deleted.append(
                {
                    "id": movement.pk,
                    "admission_id": movement.admission_id,
                    "movement_date": movement.movement_date.isoformat(),
                    "sector": movement.sector,
                    "bed": movement.bed,
                    "origin": movement.origin,
                    "discharge_type": movement.discharge_type,
                    "sequence": movement.sequence,
                    "first_seen_at": _iso(movement.first_seen_at),
                    "last_seen_at": _iso(movement.last_seen_at),
                    "source_movement_at": _iso(movement.source_movement_at),
                }
            )
            movement.delete()
        else:
            keep_by_key[key] = movement
            moved_ids.append(movement.pk)

    if moved_ids:
        PatientMovement.objects.filter(pk__in=moved_ids).update(patient=keep)

    recalculated = _recalc_sequences(keep)
    post_sequences = {str(m.pk): m.sequence for m in recalculated}

    manifest_entry = {
        "moved_ids": moved_ids,
        "updated_source_movement_at_ids": updated_source_movement_at_ids,
        "deduplicated_deleted": deduplicated_deleted,
        "prior_sequences": prior_sequences,
        "post_sequences": post_sequences,
    }
    return manifest_entry, len(moved_ids), len(deduplicated_deleted)


def _gap_fill_demographics(*, keep: Patient, merge: Patient) -> list[str]:
    gap_filled: list[str] = []
    for field in _DEMOGRAPHIC_FIELDS:
        keep_val = getattr(keep, field)
        merge_val = getattr(merge, field)
        if _is_empty_value(keep_val) and not _is_empty_value(merge_val):
            setattr(keep, field, merge_val)
            gap_filled.append(field)
    if gap_filled:
        keep.save(update_fields=[*gap_filled, "updated_at"])
    return gap_filled


def _consolidate_same_date_open_admissions(
    *,
    keep: Patient,
    keep_open: list[Admission],
    merge_open: list[Admission],
) -> uuid.UUID | None:
    if len(keep_open) != 1 or len(merge_open) != 1:
        return None
    adm_keep = keep_open[0]
    adm_merge = merge_open[0]
    if adm_keep.admission_date is None or adm_merge.admission_date is None:
        return None
    local_keep = adm_keep.admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
    local_merge = adm_merge.admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
    if local_keep != local_merge:
        return None

    older, newer = (
        (adm_keep, adm_merge) if adm_keep.pk < adm_merge.pk else (adm_merge, adm_keep)
    )
    confirmation = AdmissionSourceConfirmation(
        patient_record=keep.patient_source_key,
        local_admission_date=local_keep,
        captured_at=timezone.now(),
        failed=False,
        episodes=(
            SourceEpisode(
                source_admission_key=older.source_admission_key,
                admission_start=older.admission_date,
                admission_end=older.discharge_date,
            ),
        ),
    )
    adm_result = merge_admissions(
        first=older,
        second=newer,
        confirmation=confirmation,
        expected_fingerprint=source_confirmation_fingerprint(confirmation),
    )
    return adm_result.operation_uuid


def execute_patient_merge(
    *,
    keep: Patient,
    merge: Patient,
    run: IngestionRun | None = None,
    trigger_kind: str = PatientMergeOperation.TriggerKind.MANUAL_CLI,
    evidence_tier: str = "",
    consolidate_same_date_admissions: bool = True,
) -> PatientMergeResult:
    """Merge ``merge`` patient into ``keep`` patient atomically.

    Validates all concrete reverse FKs on ``Patient``, locks both patients in
    ascending PK order, transfers and deduplicates relations, gap-fills empty
    demographics on ``keep``, creates ``PatientSourceAlias`` +
    ``PatientIdentifierHistory``, optionally consolidates a matching same-date
    open admission pair keeping the older admission PK canonical, cancels
    queued ingestion runs for the superseded key, writes structural-only
    ``PatientMergeOperation``, and deletes ``merge``.
    """
    if keep.pk == merge.pk:
        raise ValueError("Cannot merge a patient into itself.")

    # Local imports keep clinical_docs a leaf app and ingestion decoupled at import time.
    from apps.clinical_docs.models import ClinicalEvent
    from apps.ingestion.models import IngestionRun as IngestionRunModel

    with transaction.atomic():
        locked = list(
            Patient.objects.select_for_update()
            .filter(pk__in=[keep.pk, merge.pk])
            .order_by("pk")
        )
        if len(locked) != 2:
            raise PatientMergeStateError(
                "One or both patients no longer exist; refusing to merge."
            )
        by_pk = {row.pk: row for row in locked}
        keep = by_pk[keep.pk]
        merge = by_pk[merge.pk]

        if keep.source_system != merge.source_system:
            raise PatientMergeStateError(
                "Patients belong to different source systems; refusing to merge."
            )

        build_relation_registry()

        keep_open = list(
            Admission.objects.filter(
                patient=keep, discharge_date__isnull=True
            ).order_by("pk")
        )
        merge_open = list(
            Admission.objects.filter(
                patient=merge, discharge_date__isnull=True
            ).order_by("pk")
        )

        moved_admission_ids = list(
            Admission.all_objects.filter(patient=merge)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        admissions_moved = (
            Admission.all_objects.filter(pk__in=moved_admission_ids).update(
                patient=keep
            )
            if moved_admission_ids
            else 0
        )

        moved_event_ids = list(
            ClinicalEvent.objects.filter(patient=merge)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        events_moved = (
            ClinicalEvent.objects.filter(pk__in=moved_event_ids).update(
                patient=keep
            )
            if moved_event_ids
            else 0
        )

        movement_manifest, movements_moved, movements_deduplicated = (
            _transfer_and_deduplicate_movements(keep=keep, merge=merge)
        )

        moved_history_ids = list(
            PatientIdentifierHistory.objects.filter(patient=merge)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if moved_history_ids:
            PatientIdentifierHistory.objects.filter(
                pk__in=moved_history_ids
            ).update(patient=keep)

        moved_alias_ids = list(
            PatientSourceAlias.objects.filter(patient=merge)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if moved_alias_ids:
            PatientSourceAlias.objects.filter(pk__in=moved_alias_ids).update(
                patient=keep
            )

        alias, alias_created = PatientSourceAlias.objects.get_or_create(
            source_system=keep.source_system,
            alias_key=merge.patient_source_key,
            defaults={"patient": keep},
        )
        if not alias_created and alias.patient_id != keep.pk:
            raise PatientMergeStateError(
                "Superseded patient key is already aliased to another patient."
            )

        merge_history = PatientIdentifierHistory.objects.create(
            patient=keep,
            identifier_type="patient_merge",
            old_value=merge.patient_source_key,
            new_value=keep.patient_source_key,
            ingestion_run=run,
        )

        nullified_old_case_ids = list(
            PatientRecordChangeCase.objects.filter(old_patient=merge)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        nullified_new_case_ids = list(
            PatientRecordChangeCase.objects.filter(new_patient=merge)
            .order_by("pk")
            .values_list("pk", flat=True)
        )

        gap_filled_fields = _gap_fill_demographics(keep=keep, merge=merge)

        admission_merge_op_uuid: uuid.UUID | None = None
        if consolidate_same_date_admissions:
            admission_merge_op_uuid = _consolidate_same_date_open_admissions(
                keep=keep,
                keep_open=keep_open,
                merge_open=merge_open,
            )

        cancelled_run_ids = list(
            IngestionRunModel.objects.select_for_update()
            .filter(
                status="queued",
                parameters_json__patient_record=merge.patient_source_key,
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if cancelled_run_ids:
            IngestionRunModel.objects.filter(pk__in=cancelled_run_ids).update(
                status="failed",
                failure_reason="superseded_patient_key",
                next_retry_at=None,
                finished_at=timezone.now(),
                error_message="Cancelled: patient key superseded by patient merge.",
            )

        before_state = {
            "gap_filled_fields": gap_filled_fields,
            "keep_demographics_hash_after": _demographics_hash(keep),
            "admission_merge_operation_uuid": (
                str(admission_merge_op_uuid)
                if admission_merge_op_uuid is not None
                else None
            ),
        }
        relation_manifest = {
            "admissions": {"moved_ids": moved_admission_ids},
            "events": {"moved_ids": moved_event_ids},
            "movements": movement_manifest,
            "id_history": {
                "moved_ids": moved_history_ids,
                "created_history_id": merge_history.pk,
            },
            "source_aliases": {
                "moved_ids": moved_alias_ids,
                "created_alias_id": alias.pk if alias_created else None,
            },
            "record_change_cases_as_old": {
                "nullified_ids": nullified_old_case_ids,
            },
            "record_change_cases_as_new": {
                "nullified_ids": nullified_new_case_ids,
            },
            "cancelled_runs": {"run_ids": cancelled_run_ids},
        }

        operation = PatientMergeOperation.objects.create(
            keep_patient_id=keep.pk,
            merged_patient_id=merge.pk,
            source_system=keep.source_system,
            trigger_kind=trigger_kind,
            evidence_tier=evidence_tier,
            before_state=before_state,
            relation_manifest=relation_manifest,
        )

        merge.delete()

    logger.info(
        "patient merge applied: keep_id=%s merged_id=%s operation=%s "
        "admissions=%s events=%s movements=%s dedup=%s",
        keep.pk,
        operation.merged_patient_id,
        operation.operation_uuid,
        admissions_moved,
        events_moved,
        movements_moved,
        movements_deduplicated,
    )
    return PatientMergeResult(
        operation_uuid=operation.operation_uuid,
        keep_patient_id=keep.pk,
        merged_patient_id=operation.merged_patient_id,
        admissions_moved=admissions_moved,
        events_moved=events_moved,
        movements_moved=movements_moved,
        movements_deduplicated=movements_deduplicated,
        admission_merge_operation_uuid=admission_merge_op_uuid,
        cancelled_runs=len(cancelled_run_ids),
    )


def _validate_rollback_preconditions(
    *,
    operation: PatientMergeOperation,
    keep: Patient,
) -> str:
    """Verify post-merge state has not drifted; return the superseded key."""
    from apps.clinical_docs.models import ClinicalEvent

    manifest = operation.relation_manifest
    before_state = operation.before_state

    if Patient.objects.filter(pk=operation.merged_patient_id).exists():
        raise PatientMergeRollbackBlocked(
            "Merged patient primary key already exists."
        )

    if _demographics_hash(keep) != before_state.get("keep_demographics_hash_after"):
        raise PatientMergeRollbackBlocked(
            "Keep patient demographics changed after merge; rollback refused."
        )

    history_entry = manifest["id_history"]
    merge_history = PatientIdentifierHistory.objects.filter(
        pk=history_entry["created_history_id"],
        patient=keep,
    ).first()
    if merge_history is None or not merge_history.old_value:
        raise PatientMergeRollbackBlocked(
            "Merge identifier history record is missing; rollback refused."
        )
    merged_source_key = merge_history.old_value

    if Patient.objects.filter(
        source_system=operation.source_system,
        patient_source_key=merged_source_key,
    ).exists():
        raise PatientMergeRollbackBlocked(
            "Superseded patient_source_key is already in use by another patient."
        )

    alias_entry = manifest["source_aliases"]
    created_alias_id = alias_entry.get("created_alias_id")
    if created_alias_id is not None and not (
        PatientSourceAlias.objects.filter(
            pk=created_alias_id,
            patient=keep,
        ).exists()
    ):
        raise PatientMergeRollbackBlocked(
            "Created patient source alias is no longer intact; rollback refused."
        )

    moved_adm_ids = list(manifest["admissions"]["moved_ids"])
    if (
        Admission.all_objects.filter(pk__in=moved_adm_ids, patient=keep).count()
        != len(moved_adm_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "One or more moved admissions drifted after merge."
        )

    moved_event_ids = list(manifest["events"]["moved_ids"])
    if (
        ClinicalEvent.objects.filter(pk__in=moved_event_ids, patient=keep).count()
        != len(moved_event_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "One or more moved clinical events drifted after merge."
        )

    mv_entry = manifest["movements"]
    moved_mv_ids = list(mv_entry["moved_ids"])
    if (
        PatientMovement.objects.filter(pk__in=moved_mv_ids, patient=keep).count()
        != len(moved_mv_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "One or more moved movements drifted after merge."
        )
    current_sequences = {
        str(pk): seq
        for pk, seq in PatientMovement.objects.filter(patient=keep).values_list(
            "pk", "sequence"
        )
    }
    if current_sequences != mv_entry["post_sequences"]:
        raise PatientMergeRollbackBlocked(
            "PatientMovement set or sequence changed after merge; rollback refused."
        )

    moved_hist_ids = list(history_entry["moved_ids"])
    if (
        PatientIdentifierHistory.objects.filter(
            pk__in=moved_hist_ids, patient=keep
        ).count()
        != len(moved_hist_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "Moved identifier history drifted after merge."
        )

    moved_alias_ids = list(alias_entry["moved_ids"])
    if (
        PatientSourceAlias.objects.filter(
            pk__in=moved_alias_ids, patient=keep
        ).count()
        != len(moved_alias_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "Moved source aliases drifted after merge."
        )

    old_case_ids = list(manifest["record_change_cases_as_old"]["nullified_ids"])
    if (
        PatientRecordChangeCase.objects.filter(
            pk__in=old_case_ids, old_patient__isnull=True
        ).count()
        != len(old_case_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "Record-change cases (old_patient) drifted after merge."
        )
    new_case_ids = list(manifest["record_change_cases_as_new"]["nullified_ids"])
    if (
        PatientRecordChangeCase.objects.filter(
            pk__in=new_case_ids, new_patient__isnull=True
        ).count()
        != len(new_case_ids)
    ):
        raise PatientMergeRollbackBlocked(
            "Record-change cases (new_patient) drifted after merge."
        )

    return merged_source_key


def _restore_deleted_patient(
    *,
    operation: PatientMergeOperation,
    keep: Patient,
    merged_source_key: str,
) -> Patient:
    gap_filled_fields = list(operation.before_state.get("gap_filled_fields", []))
    restored_kwargs: dict[str, Any] = {}
    for field in gap_filled_fields:
        restored_kwargs[field] = getattr(keep, field)
        setattr(keep, field, None if field == "date_of_birth" else "")

    if "name" not in gap_filled_fields:
        restored_kwargs["name"] = keep.name

    restored = Patient(
        pk=operation.merged_patient_id,
        source_system=operation.source_system,
        patient_source_key=merged_source_key,
        **restored_kwargs,
    )
    restored.save(force_insert=True)
    if gap_filled_fields:
        keep.save(update_fields=[*gap_filled_fields, "updated_at"])
    return restored


def _restore_movements(
    *,
    mv_entry: dict[str, Any],
    keep: Patient,
    restored: Patient,
) -> int:
    moved_mv_ids = list(mv_entry["moved_ids"])
    if moved_mv_ids:
        PatientMovement.objects.filter(pk__in=moved_mv_ids).update(patient=restored)

    updated_src_ids = list(mv_entry["updated_source_movement_at_ids"])
    if updated_src_ids:
        PatientMovement.objects.filter(pk__in=updated_src_ids).update(
            source_movement_at=None
        )

    recreated_count = 0
    for snap in mv_entry["deduplicated_deleted"]:
        movement_date = parse_date(snap["movement_date"])
        first_seen_at = parse_datetime(snap["first_seen_at"])
        last_seen_at = parse_datetime(snap["last_seen_at"])
        if movement_date is None or first_seen_at is None or last_seen_at is None:
            raise PatientMergeRollbackBlocked(
                "Corrupt PatientMovement timestamp in operation manifest."
            )
        mv = PatientMovement(
            pk=snap["id"],
            patient=restored,
            admission_id=snap["admission_id"],
            movement_date=movement_date,
            sector=snap["sector"],
            bed=snap["bed"],
            origin=snap["origin"],
            discharge_type=snap["discharge_type"],
            sequence=snap["sequence"],
            first_seen_at=first_seen_at,
            last_seen_at=last_seen_at,
            source_movement_at=(
                parse_datetime(snap["source_movement_at"])
                if snap["source_movement_at"] is not None
                else None
            ),
        )
        mv.save(force_insert=True)
        recreated_count += 1

    for pk_str, seq in mv_entry["prior_sequences"].items():
        PatientMovement.objects.filter(pk=int(pk_str)).update(sequence=seq)

    return len(moved_mv_ids) + recreated_count


def rollback_patient_merge(
    operation_uuid: uuid.UUID | str,
) -> PatientMergeRollbackResult:
    """Reverse one patient merge operation atomically or fail closed on drift."""
    from apps.clinical_docs.models import ClinicalEvent

    op_uuid = uuid.UUID(str(operation_uuid))

    with transaction.atomic():
        operation = PatientMergeOperation.objects.select_for_update().get(
            operation_uuid=op_uuid
        )
        if operation.rolled_back_at is not None:
            raise PatientMergeRollbackBlocked(
                "This patient merge operation has already been rolled back."
            )

        keep = (
            Patient.objects.select_for_update()
            .filter(pk=operation.keep_patient_id)
            .first()
        )
        if keep is None:
            raise PatientMergeRollbackBlocked(
                "Surviving patient no longer exists; rollback refused."
            )

        build_relation_registry()
        merged_source_key = _validate_rollback_preconditions(
            operation=operation,
            keep=keep,
        )

        adm_op_uuid = operation.before_state.get("admission_merge_operation_uuid")
        if adm_op_uuid:
            adm_op = AdmissionMergeOperation.objects.select_for_update().get(
                operation_uuid=uuid.UUID(adm_op_uuid)
            )
            try:
                rollback_admission_merge(operation=adm_op)
            except MergeRollbackBlocked as exc:
                raise PatientMergeRollbackBlocked(str(exc)) from exc

        manifest = operation.relation_manifest
        reverted: dict[str, int] = {}

        created_alias_id = manifest["source_aliases"].get("created_alias_id")
        if created_alias_id is not None:
            PatientSourceAlias.objects.filter(
                pk=created_alias_id, patient=keep
            ).delete()

        restored = _restore_deleted_patient(
            operation=operation,
            keep=keep,
            merged_source_key=merged_source_key,
        )

        moved_adm_ids = list(manifest["admissions"]["moved_ids"])
        if moved_adm_ids:
            Admission.all_objects.filter(pk__in=moved_adm_ids).update(
                patient=restored
            )
        reverted["admissions"] = len(moved_adm_ids)

        moved_event_ids = list(manifest["events"]["moved_ids"])
        if moved_event_ids:
            ClinicalEvent.objects.filter(pk__in=moved_event_ids).update(
                patient=restored
            )
        reverted["events"] = len(moved_event_ids)

        reverted["movements"] = _restore_movements(
            mv_entry=manifest["movements"],
            keep=keep,
            restored=restored,
        )

        moved_hist_ids = list(manifest["id_history"]["moved_ids"])
        if moved_hist_ids:
            PatientIdentifierHistory.objects.filter(pk__in=moved_hist_ids).update(
                patient=restored
            )
        reverted["id_history"] = len(moved_hist_ids)

        moved_alias_ids = list(manifest["source_aliases"]["moved_ids"])
        if moved_alias_ids:
            PatientSourceAlias.objects.filter(pk__in=moved_alias_ids).update(
                patient=restored
            )
        reverted["source_aliases"] = len(moved_alias_ids)

        old_case_ids = list(manifest["record_change_cases_as_old"]["nullified_ids"])
        if old_case_ids:
            PatientRecordChangeCase.objects.filter(pk__in=old_case_ids).update(
                old_patient=restored
            )
        reverted["record_change_cases_as_old"] = len(old_case_ids)

        new_case_ids = list(manifest["record_change_cases_as_new"]["nullified_ids"])
        if new_case_ids:
            PatientRecordChangeCase.objects.filter(pk__in=new_case_ids).update(
                new_patient=restored
            )
        reverted["record_change_cases_as_new"] = len(new_case_ids)

        operation.rolled_back_at = timezone.now()
        operation.save(update_fields=["rolled_back_at"])

    logger.info(
        "patient merge rolled back: operation=%s keep_id=%s restored_id=%s",
        operation.operation_uuid,
        keep.pk,
        restored.pk,
    )
    return PatientMergeRollbackResult(
        operation_uuid=operation.operation_uuid,
        keep_patient_id=keep.pk,
        restored_patient_id=restored.pk,
        reverted_relations=reverted,
    )
