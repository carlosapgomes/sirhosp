"""Stage 2 record-change evaluation and Gold/Silver auto-consolidation."""

from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    Admission,
    Patient,
    PatientMergeOperation,
    PatientRecordChangeCase,
)
from apps.patients.patient_merge import execute_patient_merge

logger = logging.getLogger(__name__)

TZ_ADMISSION_IDENTITY = ZoneInfo("America/Bahia")

_PROVISIONAL_NAME_PREFIXES: tuple[str, ...] = (
    "RN DE",
    "RN ",
    "RECEM NASCIDO",
    "FILHO DE",
    "GEMELAR",
)


def normalize_person_name(value: str | None) -> str:
    """Normalize a person's name (NFKD accent-stripped, collapsed spaces, upper)."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(ascii_only.split()).upper()


def _normalize_identifier(value: str | None) -> str:
    """Normalize CPF/CNS strings by stripping whitespace and punctuation."""
    if not value:
        return ""
    return re.sub(r"[\s.\-/]+", "", value.strip()).upper()


def _is_provisional_name(name: str | None) -> bool:
    """Return True for provisional newborn/placeholder names that cannot Silver-merge."""
    normalized = normalize_person_name(name).replace("-", " ")
    normalized = " ".join(normalized.split())
    if not normalized:
        return True
    for prefix in _PROVISIONAL_NAME_PREFIXES:
        stripped_prefix = prefix.strip()
        if prefix.endswith(" "):
            if normalized.startswith(prefix) or normalized == stripped_prefix:
                return True
        elif normalized == stripped_prefix or normalized.startswith(f"{stripped_prefix} "):
            return True
        elif stripped_prefix == "GEMELAR" and normalized.startswith("GEMELAR"):
            return True
    return False


def _has_timestamp_precision(dt: datetime | None) -> bool:
    """Return True when ``dt`` carries sub-day precision in ``America/Bahia``."""
    if dt is None:
        return False
    local_dt = dt.astimezone(TZ_ADMISSION_IDENTITY)
    return (
        local_dt.hour,
        local_dt.minute,
        local_dt.second,
        local_dt.microsecond,
    ) != (0, 0, 0, 0)


def _both_intents_succeeded(*, new_source_key: str, since: datetime) -> bool:
    """Return True when both admissions_only and demographics_only succeeded >= ``since``."""
    for intent in ("admissions_only", "demographics_only"):
        matched = IngestionRun.objects.filter(
            intent=intent,
            status="succeeded",
            parameters_json__patient_record=new_source_key,
        ).filter(
            Q(finished_at__gte=since)
            | Q(finished_at__isnull=True, started_at__gte=since)
        ).exists()
        if not matched:
            return False
    return True


def _find_demographic_conflict(old_patient: Patient, new_patient: Patient) -> str | None:
    """Return a structural conflict code if any non-empty strong field diverges."""
    old_cpf = _normalize_identifier(old_patient.cpf)
    new_cpf = _normalize_identifier(new_patient.cpf)
    if old_cpf and new_cpf and old_cpf != new_cpf:
        return "cpf_conflict"

    old_cns = _normalize_identifier(old_patient.cns)
    new_cns = _normalize_identifier(new_patient.cns)
    if old_cns and new_cns and old_cns != new_cns:
        return "cns_conflict"

    if (
        old_patient.date_of_birth is not None
        and new_patient.date_of_birth is not None
        and old_patient.date_of_birth != new_patient.date_of_birth
    ):
        return "date_of_birth_conflict"

    old_mother = normalize_person_name(old_patient.mother_name)
    new_mother = normalize_person_name(new_patient.mother_name)
    if old_mother and new_mother and old_mother != new_mother:
        return "mother_name_conflict"

    return None


def _classify_evidence_tier(
    *,
    old_patient: Patient,
    new_patient: Patient,
    old_adm: Admission,
    new_adm: Admission,
    case: PatientRecordChangeCase,
) -> tuple[str, str]:
    """Classify confirmation strength as ``gold``, ``silver``, or ``""`` (manual)."""
    old_cpf = _normalize_identifier(old_patient.cpf)
    new_cpf = _normalize_identifier(new_patient.cpf)
    if old_cpf and old_cpf == new_cpf:
        return PatientRecordChangeCase.EvidenceTier.GOLD, "gold_cpf"

    old_cns = _normalize_identifier(old_patient.cns)
    new_cns = _normalize_identifier(new_patient.cns)
    if old_cns and old_cns == new_cns:
        return PatientRecordChangeCase.EvidenceTier.GOLD, "gold_cns"

    old_mother = normalize_person_name(old_patient.mother_name)
    new_mother = normalize_person_name(new_patient.mother_name)
    if (
        old_patient.date_of_birth is not None
        and old_patient.date_of_birth == new_patient.date_of_birth
        and old_mother
        and old_mother == new_mother
    ):
        return PatientRecordChangeCase.EvidenceTier.GOLD, "gold_dob_mother"

    norm_old_name = normalize_person_name(old_patient.name)
    norm_new_name = normalize_person_name(new_patient.name)
    if not norm_old_name or norm_old_name != norm_new_name:
        return "", "name_mismatch"

    if _is_provisional_name(old_patient.name) or _is_provisional_name(new_patient.name):
        return "", "provisional_name"

    if not (
        _has_timestamp_precision(old_adm.admission_date)
        and _has_timestamp_precision(new_adm.admission_date)
        and old_adm.admission_date == new_adm.admission_date
    ):
        return "", "missing_or_mismatched_admission_timestamp"

    old_loc = (old_adm.ward.strip(), old_adm.bed.strip())
    new_loc = (new_adm.ward.strip(), new_adm.bed.strip())
    case_loc = (case.ward.strip(), case.bed.strip())
    effective_new_loc = new_loc if (new_loc[0] or new_loc[1]) else case_loc
    if not old_loc[0] or not old_loc[1] or old_loc != effective_new_loc:
        return "", "ward_bed_mismatch"

    return PatientRecordChangeCase.EvidenceTier.SILVER, "silver_timestamp_bed_name"


def _mark_manual_review(
    case: PatientRecordChangeCase, *, reason: str
) -> PatientRecordChangeCase:
    case.status = PatientRecordChangeCase.Status.MANUAL_REVIEW_REQUIRED
    case.resolution_notes = reason[:255]
    case.save(update_fields=["status", "resolution_notes", "updated_at"])
    return case


def evaluate_pending_record_change_for_key(
    *,
    patient_record: str,
    source_system: str = "tasy",
    run: IngestionRun | None = None,
) -> PatientRecordChangeCase | None:
    """Evaluate a pending ``PatientRecordChangeCase`` after intent completion.

    Acquires a row lock on the pending case inside ``transaction.atomic()``
    so concurrent ``admissions_only`` and ``demographics_only`` completions
    cannot double-merge.
    """
    key = (patient_record or "").strip()
    if not key:
        return None

    with transaction.atomic():
        pending_cases = list(
            PatientRecordChangeCase.objects.select_for_update()
            .filter(
                source_system=source_system,
                new_source_key=key,
                status=PatientRecordChangeCase.Status.PENDING_CONFIRMATION,
                resolved_at__isnull=True,
            )
            .order_by("pk")
        )
        if not pending_cases:
            return None

        if len(pending_cases) > 1:
            for extra in pending_cases:
                _mark_manual_review(extra, reason="multiple_pending_cases")
            return pending_cases[0]

        case = pending_cases[0]

        if not _both_intents_succeeded(
            new_source_key=key,
            since=case.created_at,
        ):
            return None

        old_patient = case.old_patient or Patient.objects.filter(
            source_system=source_system,
            patient_source_key=case.old_source_key,
        ).first()
        new_patient = case.new_patient or Patient.objects.filter(
            source_system=source_system,
            patient_source_key=case.new_source_key,
        ).first()
        if (
            old_patient is None
            or new_patient is None
            or old_patient.pk == new_patient.pk
        ):
            return _mark_manual_review(case, reason="missing_patient_record")

        conflict_reason = _find_demographic_conflict(old_patient, new_patient)
        if conflict_reason is not None:
            case.status = PatientRecordChangeCase.Status.CONFLICT
            case.resolution_notes = conflict_reason
            case.resolved_at = timezone.now()
            case.save(
                update_fields=[
                    "status",
                    "resolution_notes",
                    "resolved_at",
                    "updated_at",
                ]
            )
            return case

        old_open = list(
            Admission.objects.filter(
                patient=old_patient, discharge_date__isnull=True
            ).order_by("pk")
        )
        new_open = list(
            Admission.objects.filter(
                patient=new_patient, discharge_date__isnull=True
            ).order_by("pk")
        )
        if len(old_open) != 1 or len(new_open) != 1:
            return _mark_manual_review(case, reason="open_admission_count_mismatch")

        old_adm = old_open[0]
        new_adm = new_open[0]
        if old_adm.admission_date is None or new_adm.admission_date is None:
            return _mark_manual_review(case, reason="missing_admission_date")

        old_local_date = old_adm.admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
        new_local_date = new_adm.admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
        if old_local_date != new_local_date:
            return _mark_manual_review(case, reason="admission_local_date_mismatch")

        evidence_tier, tier_reason = _classify_evidence_tier(
            old_patient=old_patient,
            new_patient=new_patient,
            old_adm=old_adm,
            new_adm=new_adm,
            case=case,
        )
        if not evidence_tier:
            return _mark_manual_review(case, reason=tier_reason)

        trigger_kind = (
            PatientMergeOperation.TriggerKind.AUTO_GOLD
            if evidence_tier == PatientRecordChangeCase.EvidenceTier.GOLD
            else PatientMergeOperation.TriggerKind.AUTO_SILVER
        )
        merge_result = execute_patient_merge(
            keep=new_patient,
            merge=old_patient,
            run=run,
            trigger_kind=trigger_kind,
            evidence_tier=evidence_tier,
            consolidate_same_date_admissions=True,
        )
        merge_op = PatientMergeOperation.objects.get(
            operation_uuid=merge_result.operation_uuid
        )
        # Refresh so SET_NULL on old_patient (deleted during merge) is reflected
        # in memory before saving the case status.
        case.refresh_from_db()
        case.status = PatientRecordChangeCase.Status.AUTO_MERGED
        case.evidence_tier = evidence_tier
        case.merge_operation = merge_op
        case.resolution_notes = tier_reason
        case.resolved_at = timezone.now()
        case.save(
            update_fields=[
                "status",
                "evidence_tier",
                "merge_operation",
                "resolution_notes",
                "resolved_at",
                "updated_at",
            ]
        )
        logger.info(
            "record-change case auto-merged: case_id=%s tier=%s operation=%s",
            case.pk,
            evidence_tier,
            merge_op.operation_uuid,
        )
        return case
