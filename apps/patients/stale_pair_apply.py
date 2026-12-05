"""Bounded, reversible apply of confirmed stale-admission pairs (RSDP-S4).

The CLI captures the source for at most ``--limit`` inspected pairs (RSDP-S2
decision), then this module applies only the confirmed eligible subset as ONE
transactional batch:

- before the capture the command records a structural signature of each pair
  and of every suspicion case attached to its two rows;
- the source capture runs outside any clinical transaction and without row
  locks;
- the batch opens one transaction, locks every admission and case of the
  subset in deterministic primary-key order, then revalidates the signature,
  the canonical cohort (including a newly inserted third row), the relation
  exclusions, the absence of equivalent active ingestion work and the source
  confirmation freshness/period before the first merge;
- the operator canary is reconfirmed inside that transaction after the batch
  locks and its operation rows stay locked until commit, so a concurrent
  rollback of the canary cannot complete between the reconfirmation and the
  write;
- the confirmation freshness is re-read with the current clock immediately
  before EACH merge, so a capture cannot expire while the batch runs;
- any drift, expiration or merge failure aborts the whole batch with zero
  committed merges, case transitions or audits.

Audit uses the existing ``backfill`` provenance sub-payload (never a new
top-level relation key, which would break the relation registry and the batch
collection/rollback) and records the batch UUID, item order, the fixed
operation identifier, the operator label/backup reference and, when present,
the validated canary batch. Merge execution keeps the S3 opt-in
(``resolve_stale_cases=True``), so the pair's suspicion cases are concluded in
the same audit and restored by the existing rollback commands.

No deployment, maintenance window, backup or real source access is automated
here: the operator asserts those checkpoints through the CLI flags.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Optional

from django.db import transaction
from django.utils import timezone

from apps.ingestion.models import IngestionRun
from apps.patients.admission_merge import merge_admissions
from apps.patients.backfill import (
    KIND_MERGE_OPERATION,
    STALE_PAIR_BACKFILL_OPERATION,
    collect_backfill_batch_items,
)
from apps.patients.models import Admission, AdmissionMergeOperation, StaleAdmissionCase
from apps.patients.reconciliation import backfill_batch_payload
from apps.patients.stale_pair_remediation import (
    CONFIRMATION_CONFIRMED,
    MAX_SOURCE_INSPECTED_PAIRS,
    SourceHistoryCapture,
    StalePairCandidate,
    StalePairPeriod,
    _classify,
    _local_date,
    decide_pair_confirmation,
    pair_merge_authorization,
)

logger = logging.getLogger(__name__)

APPLY_CAP_WITHOUT_CANARY = 5
"""Pairs accepted by apply when no validated canary is referenced (D2)."""

CANARY_MAX_MERGES = 5
"""Maximum merges of a canary batch of this operation (D2)."""

ACTIVE_INGESTION_RUN = "active_ingestion_run"
"""Capture refusal: an equivalent ingestion run is still queued/running."""

_ACTIVE_RUN_STATUSES = ("queued", "running")
_ADMISSION_WRITER_INTENTS = ("admissions_only", "full_sync", "full_admission_sync")
"""Intents that capture and persist admissions for one patient."""

_BATCH_OPERATION_KEY = "operation"
_BATCH_LABEL_KEY = "label"
_BATCH_BACKUP_REF_KEY = "backup_ref"
_BATCH_CANARY_KEY = "validated_canary"

_CANARY_REFERENCE_MESSAGE = (
    "The validated canary reference does not resolve to an intact, "
    "non-reverted batch of 1-5 merges of this operation."
)
_SIGNATURE_CHANGED_MESSAGE = (
    "The pair changed after the local inspection; the batch was aborted."
)
_COHORT_CHANGED_MESSAGE = (
    "The pair's canonical cohort changed after the local inspection; the "
    "batch was aborted."
)
_ACTIVE_WORK_MESSAGE = (
    "Equivalent ingestion work is active for the pair; the batch was aborted."
)
_CONFIRMATION_REFUSED_MESSAGE = (
    "The source confirmation is no longer valid under the row locks; the "
    "batch was aborted."
)
_MISSING_START_MESSAGE = (
    "The pair has no known admission start; it cannot be applied."
)
_EMPTY_BATCH_MESSAGE = "Apply requires at least one confirmed pair."
_LABEL_MESSAGE = "Apply requires a non-empty operator label."
_BACKUP_REF_MESSAGE = "Apply requires a non-empty backup reference."
_CAP_MESSAGE = (
    f"Apply above {APPLY_CAP_WITHOUT_CANARY} pairs requires the validated "
    "canary reference of this operation."
)
_LIMIT_CAP_MESSAGE = (
    f"Apply accepts at most {MAX_SOURCE_INSPECTED_PAIRS} inspected pairs per "
    "invocation."
)
_REPEATED_PAIR_MESSAGE = "Apply received the same pair more than once."


class StalePairApplyError(Exception):
    """Base class of the bounded stale-pair apply errors."""


class StalePairApplyPreconditionError(StalePairApplyError):
    """A batch precondition failed; nothing in the batch was committed."""


class StalePairCanaryError(StalePairApplyError):
    """The operator canary reference does not authorize the larger limit."""


# ---------------------------------------------------------------------------
# Structural signature (captured before the source read)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StaleAdmissionSignature:
    """Structural fields of one pair row (never patient identity)."""

    admission_id: int
    patient_id: int
    admission_date: datetime
    discharge_date: Optional[datetime]
    ward: str
    bed: str
    merged_into_id: Optional[int]
    updated_at: datetime


@dataclass(frozen=True)
class StaleCaseSignature:
    """Structural resolution state of one suspicion case of the pair."""

    case_id: int
    admission_id: int
    resolved_at: Optional[datetime]
    resolution_reason: str
    updated_at: datetime


@dataclass(frozen=True)
class StalePairSignature:
    """Pre-capture structural boundary of one pair and its cases."""

    patient_id: int
    source_system: str
    local_admission_date: date
    lower: StaleAdmissionSignature
    higher: StaleAdmissionSignature
    cases: tuple[StaleCaseSignature, ...]


def _row_signature(admission: Admission) -> StaleAdmissionSignature:
    if admission.admission_date is None:
        raise StalePairApplyPreconditionError(_MISSING_START_MESSAGE)
    return StaleAdmissionSignature(
        admission_id=admission.pk,
        patient_id=admission.patient_id,
        admission_date=admission.admission_date,
        discharge_date=admission.discharge_date,
        ward=admission.ward,
        bed=admission.bed,
        merged_into_id=admission.merged_into_id,
        updated_at=admission.updated_at,
    )


def build_pair_signature(
    *, lower: Admission, higher: Admission
) -> StalePairSignature:
    """Capture the pair and case boundary used by the locked revalidation."""
    if lower.admission_date is None:
        raise StalePairApplyPreconditionError(_MISSING_START_MESSAGE)
    cases = tuple(
        StaleCaseSignature(
            case_id=case.pk,
            admission_id=case.admission_id,
            resolved_at=case.resolved_at,
            resolution_reason=case.resolution_reason,
            updated_at=case.updated_at,
        )
        for case in StaleAdmissionCase.objects.filter(
            admission_id__in=(lower.pk, higher.pk)
        ).order_by("pk")
    )
    return StalePairSignature(
        patient_id=lower.patient_id,
        source_system=lower.source_system,
        local_admission_date=_local_date(lower.admission_date),
        lower=_row_signature(lower),
        higher=_row_signature(higher),
        cases=cases,
    )


# ---------------------------------------------------------------------------
# Equivalence checks (no source access)
# ---------------------------------------------------------------------------


def active_admission_work_exists(*, patient_record: str) -> bool:
    """True when equivalent ingestion work still owns the patient's episode.

    A queued/running run that captures and persists admissions for the same
    patient could change the pair after the source capture; the pair is
    refused instead of racing. An unreadable record fails closed.
    """
    record = (patient_record or "").strip()
    if not record:
        return True
    return IngestionRun.objects.filter(
        status__in=_ACTIVE_RUN_STATUSES,
        intent__in=_ADMISSION_WRITER_INTENTS,
        parameters_json__patient_record=record,
    ).exists()


def _is_canary_batch_intact(batch_uuid: uuid.UUID) -> bool:
    """Validate one operator-attested canary batch of this operation.

    The reference must resolve to exactly 1-5 merge operations created by
    this remediation, all still applied (not reverted). Historical backfill
    batches, batches of other operations, empty/malformed references and
    reverted batches never unlock the larger limit.
    """
    try:
        items = collect_backfill_batch_items(batch_uuid=batch_uuid)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    if not 1 <= len(items) <= CANARY_MAX_MERGES:
        return False
    for item in items:
        operation = item.merge_operation
        if item.kind != KIND_MERGE_OPERATION or operation is None:
            return False
        payload = operation.relation_manifest.get("backfill")
        if not isinstance(payload, dict):
            return False
        if payload.get(_BATCH_OPERATION_KEY) != STALE_PAIR_BACKFILL_OPERATION:
            return False
        if operation.rolled_back_at is not None:
            return False
        if not Admission.all_objects.filter(
            pk=operation.merged_admission_id,
            merged_into_id=operation.canonical_admission_id,
        ).exists():
            return False
    return True


def validate_canary_reference(raw: str) -> uuid.UUID:
    """Parse and validate the ``--validated-canary`` batch reference."""
    try:
        batch_uuid = uuid.UUID((raw or "").strip())
    except (AttributeError, TypeError, ValueError):
        raise StalePairCanaryError(_CANARY_REFERENCE_MESSAGE) from None
    if not _is_canary_batch_intact(batch_uuid):
        raise StalePairCanaryError(_CANARY_REFERENCE_MESSAGE)
    return batch_uuid


# ---------------------------------------------------------------------------
# Batch apply
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfirmedStalePair:
    """One confirmed pair entering the locked batch."""

    candidate: StalePairCandidate
    period: StalePairPeriod
    patient_record: str
    capture: SourceHistoryCapture
    signature: StalePairSignature


@dataclass(frozen=True)
class StalePairApplyResult:
    """Structural outcome of one committed stale-pair batch."""

    operation: str
    batch_uuid: uuid.UUID
    merges: int


def _canonical_group_rows(
    *, patient_id: int, source_system: str, local_date: date
) -> list[Admission]:
    """Canonical rows of one patient/system/local-date group, oldest first.

    Read under the locked batch transaction: a third canonical row inserted
    for the same patient/system/date changes the group and aborts the batch.
    """
    rows = Admission.objects.filter(
        patient_id=patient_id,
        source_system=source_system,
        admission_date__isnull=False,
    ).order_by("pk")
    return [
        row
        for row in rows
        if row.admission_date is not None
        and _local_date(row.admission_date) == local_date
    ]


def _lock_batch_rows(pairs: tuple[ConfirmedStalePair, ...]) -> None:
    """Lock every admission and suspicion case of the subset deterministically."""
    admission_ids = sorted(
        {
            pk
            for pair in pairs
            for pk in (
                pair.candidate.lower_pk_admission_id,
                pair.candidate.higher_pk_admission_id,
            )
        }
    )
    list(
        Admission.all_objects.select_for_update()
        .filter(pk__in=admission_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        StaleAdmissionCase.objects.select_for_update()
        .filter(admission_id__in=admission_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _reconfirm_canary_under_locks(*, batch_uuid: uuid.UUID) -> None:
    """Reconfirm the operator canary inside the batch transaction.

    Called after the batch rows are locked. The canary's merge-operation
    rows are locked in primary-key order and held until commit: a rollback
    marks ``rolled_back_at`` on those same rows, so it either committed
    before this lock (and the reconfirmation refuses the reverted batch) or
    waits until this batch commits. Locking the operations after the
    admissions and cases follows the same order the rollback uses, so the
    two paths cannot deadlock on overlapping rows. The pre-transaction
    validation remains only an early refusal.
    """
    list(
        AdmissionMergeOperation.objects.select_for_update()
        .filter(relation_manifest__backfill__batch_uuid=str(batch_uuid))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if not _is_canary_batch_intact(batch_uuid):
        raise StalePairCanaryError(_CANARY_REFERENCE_MESSAGE)


def _locked_rows(pair: ConfirmedStalePair) -> tuple[Admission, Admission]:
    rows = {
        row.pk: row
        for row in Admission.all_objects.filter(
            pk__in=(
                pair.candidate.lower_pk_admission_id,
                pair.candidate.higher_pk_admission_id,
            )
        )
    }
    lower = rows.get(pair.candidate.lower_pk_admission_id)
    higher = rows.get(pair.candidate.higher_pk_admission_id)
    if lower is None or higher is None:
        raise StalePairApplyPreconditionError(_SIGNATURE_CHANGED_MESSAGE)
    return lower, higher


def _require_fresh_confirmation(
    pair: ConfirmedStalePair, *, inspected_at: datetime, now: datetime
) -> None:
    """Refuse the pair unless its capture is still fresh at ``now`` (D3)."""
    decision = decide_pair_confirmation(
        period=pair.period,
        capture=pair.capture,
        inspected_at=inspected_at,
        now=now,
    )
    if decision != CONFIRMATION_CONFIRMED:
        raise StalePairApplyPreconditionError(_CONFIRMATION_REFUSED_MESSAGE)


def _revalidate_pair(
    pair: ConfirmedStalePair, *, inspected_at: datetime, now: datetime
) -> StalePairPeriod:
    """Revalidate one pair under the row locks, before any merge.

    Returns the fresh local period the merge authorization must reproduce.
    """
    lower, higher = _locked_rows(pair)
    if build_pair_signature(lower=lower, higher=higher) != pair.signature:
        raise StalePairApplyPreconditionError(_SIGNATURE_CHANGED_MESSAGE)

    group = _canonical_group_rows(
        patient_id=pair.signature.patient_id,
        source_system=pair.signature.source_system,
        local_date=pair.candidate.local_admission_date,
    )
    if [row.pk for row in group] != [lower.pk, higher.pk]:
        raise StalePairApplyPreconditionError(_COHORT_CHANGED_MESSAGE)

    reason, candidate = _classify([lower, higher])
    if candidate is None or candidate != pair.candidate:
        raise StalePairApplyPreconditionError(_COHORT_CHANGED_MESSAGE)

    if active_admission_work_exists(patient_record=pair.patient_record):
        raise StalePairApplyPreconditionError(_ACTIVE_WORK_MESSAGE)

    closed = lower if lower.discharge_date is not None else higher
    if lower.admission_date is None or closed.discharge_date is None:
        raise StalePairApplyPreconditionError(_CONFIRMATION_REFUSED_MESSAGE)
    period = StalePairPeriod(
        local_admission_date=pair.candidate.local_admission_date,
        admission_start=lower.admission_date,
        discharge_end=closed.discharge_date,
    )
    if period != pair.period:
        raise StalePairApplyPreconditionError(_CONFIRMATION_REFUSED_MESSAGE)
    _require_fresh_confirmation(pair, inspected_at=inspected_at, now=now)
    return period


def _batch_payload(
    *,
    batch_uuid: uuid.UUID,
    order: int,
    label: str,
    backup_ref: str,
    validated_canary: Optional[uuid.UUID],
) -> dict:
    """Provenance sub-payload recorded inside the existing ``backfill`` entry."""
    payload: dict = {
        "batch_uuid": str(batch_uuid),
        "item_order": order,
        _BATCH_OPERATION_KEY: STALE_PAIR_BACKFILL_OPERATION,
        _BATCH_LABEL_KEY: label,
        _BATCH_BACKUP_REF_KEY: backup_ref,
    }
    if validated_canary is not None:
        payload[_BATCH_CANARY_KEY] = str(validated_canary)
    return payload


def apply_confirmed_pairs(
    *,
    pairs: tuple[ConfirmedStalePair, ...],
    label: str,
    backup_ref: str,
    validated_canary: Optional[uuid.UUID],
    inspected_at: datetime,
    clock: Optional[Callable[[], datetime]] = None,
) -> StalePairApplyResult:
    """Apply the confirmed subset as ONE atomic, audited batch.

    Preconditions are validated before the transaction; the canary and the
    pair confirmation are revalidated under the locks, and the freshness is
    re-read immediately before each merge. A single failing merge, expired
    confirmation or drift aborts everything with zero writes.
    """
    if not pairs:
        raise StalePairApplyPreconditionError(_EMPTY_BATCH_MESSAGE)
    if not (label or "").strip():
        raise StalePairApplyPreconditionError(_LABEL_MESSAGE)
    if not (backup_ref or "").strip():
        raise StalePairApplyPreconditionError(_BACKUP_REF_MESSAGE)
    if len(pairs) > MAX_SOURCE_INSPECTED_PAIRS:
        raise StalePairApplyPreconditionError(_LIMIT_CAP_MESSAGE)
    if len(pairs) > APPLY_CAP_WITHOUT_CANARY and validated_canary is None:
        raise StalePairApplyPreconditionError(_CAP_MESSAGE)
    if validated_canary is not None and not _is_canary_batch_intact(
        validated_canary
    ):
        raise StalePairCanaryError(_CANARY_REFERENCE_MESSAGE)

    ordered = tuple(
        sorted(
            pairs,
            key=lambda pair: (
                pair.candidate.lower_pk_admission_id,
                pair.candidate.higher_pk_admission_id,
            ),
        )
    )
    keys = {
        (
            pair.candidate.lower_pk_admission_id,
            pair.candidate.higher_pk_admission_id,
        )
        for pair in ordered
    }
    if len(keys) != len(ordered):
        raise StalePairApplyPreconditionError(_REPEATED_PAIR_MESSAGE)

    current_clock = clock if clock is not None else timezone.now
    batch_uuid = uuid.uuid4()
    with transaction.atomic():
        _lock_batch_rows(ordered)
        if validated_canary is not None:
            _reconfirm_canary_under_locks(batch_uuid=validated_canary)
        for pair in ordered:
            _revalidate_pair(
                pair, inspected_at=inspected_at, now=current_clock()
            )

        for order, pair in enumerate(ordered, start=1):
            # D3 measures the ten-minute TTL immediately before the write:
            # the batch may run for a while, so freshness is re-read with the
            # current clock before EACH merge instead of once for the subset.
            _require_fresh_confirmation(
                pair, inspected_at=inspected_at, now=current_clock()
            )
            authorization = pair_merge_authorization(
                patient_record=pair.patient_record,
                period=pair.period,
                capture=pair.capture,
                decision=CONFIRMATION_CONFIRMED,
            )
            with backfill_batch_payload(
                _batch_payload(
                    batch_uuid=batch_uuid,
                    order=order,
                    label=label,
                    backup_ref=backup_ref,
                    validated_canary=validated_canary,
                )
            ):
                merge_admissions(
                    first=Admission.all_objects.get(
                        pk=pair.candidate.lower_pk_admission_id
                    ),
                    second=Admission.all_objects.get(
                        pk=pair.candidate.higher_pk_admission_id
                    ),
                    confirmation=authorization.confirmation,
                    expected_fingerprint=authorization.fingerprint,
                    resolve_stale_cases=True,
                )

    logger.info(
        "stale-pair batch applied: operation=%s batch_uuid=%s merges=%s",
        STALE_PAIR_BACKFILL_OPERATION,
        batch_uuid,
        len(ordered),
    )
    return StalePairApplyResult(
        operation=STALE_PAIR_BACKFILL_OPERATION,
        batch_uuid=batch_uuid,
        merges=len(ordered),
    )
