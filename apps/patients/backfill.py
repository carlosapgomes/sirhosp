"""Bounded dry-run backfill planning, apply and rollback (RPSA-S9).

Pure planning over approved cohorts plus orchestration helpers that
mutate exclusively through the online services:

- duplicates: :func:`apps.patients.admission_merge.decide_merge_eligibility`
  + ``merge_admissions`` (the online source-confirmation path, including
  fingerprint freshness re-validation under row locks);
- exact hospital discharges: ``DischargeRecord`` with a valid ``saida_em``
  and exactly one canonical same-patient same-local-admission-date
  admission, replayed via
  :func:`apps.discharges.services.reconcile_discharge_record`;
- mirror exits: ``DischargeRecord`` still pending that is not eligible for
  the exact cohort, whose patient resolves uniquely and has EXACTLY one
  closed canonical admission whose period mirrors the exit
  (``admission_date <= alta_em <= discharge_date``). Apply emits the
  provenance event directly (``reason_code="mirror_exit"``) and closes
  the evidence WITHOUT touching the admission; rollback (batch and
  single operation) restores the evidence to ``pending`` inside the same
  transaction after ``reverse_reconciliation`` appends the inverse event
  (design D5 — the admission stays counted in the canonical series);
- deaths with date-confirmed evidence: a complete datetime plus one
  compatible admission, or a date-only death that uniquely matches one
  admission at date granularity, replayed via
  :func:`apps.deaths.services.reconcile_death_record`.

Everything else (temporal-only matches, absent evidence, ambiguity) is
counted for manual review only and never applied. The plan carries no
patient identity; apply/rollback record batch linkage append-only in the
existing audit payloads (``backfill.batch_uuid``/``item_order``) through
the ambient hook in :mod:`apps.patients.reconciliation`. Mutations run
through the online services, with one deliberate exception: a mirror-exit
item cannot go through ``apply_discharge_exit`` (which would mutate the
admission), so its provenance event and evidence close are written here,
append-only, inside the same bounded transaction. Summary/refresh
pipelines are never started here.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Optional, Union

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.deaths.models import DeathRecord
from apps.deaths.services import (
    _parse_death_date,
    _parse_death_datetime,
    reconcile_death_record,
)
from apps.discharges.models import DischargeRecord
from apps.discharges.services import _parse_admission_date, reconcile_discharge_record
from apps.patients.admission_merge import (
    ELIGIBLE,
    AdmissionSourceConfirmation,
    SourceEpisode,
    decide_merge_eligibility,
    merge_admissions,
    rollback_admission_merge,
)
from apps.patients.models import (
    EXIT_HOSPITAL_DISCHARGE,
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
    RECONCILIATION_STATUS_PENDING,
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    AdmissionMergeOperation,
    Patient,
    ReconciliationEvent,
)
from apps.patients.reconciliation import (
    EVIDENCE_PRIOR_STATUS_DETAILS_KEY,
    EVIDENCE_SOURCE_DEATH_RECORD,
    EVIDENCE_SOURCE_DISCHARGE_RECORD,
    DischargeExitEvidence,
    DischargeMatchDecision,
    apply_discharge_exit,
    backfill_batch_payload,
    current_backfill_payload,
    decide_discharge_match,
    reverse_reconciliation,
)
from apps.patients.services import (
    MATCH_UNIQUE_LOCAL_DATE,
    TZ_ADMISSION_IDENTITY,
    _bahia_day_bounds,
)

COHORT_DUPLICATES = "duplicates"
COHORT_DISCHARGES = "discharges"
COHORT_MIRROR_EXITS = "mirror_exits"
COHORT_DEATHS = "deaths"
COHORT_ORDER = (
    COHORT_DUPLICATES,
    COHORT_DISCHARGES,
    COHORT_MIRROR_EXITS,
    COHORT_DEATHS,
)

KIND_RECONCILIATION_EVENT = "reconciliation_event"
KIND_MERGE_OPERATION = "merge_operation"

REASON_MIRROR_EXIT = "mirror_exit"
"""Audit reason_code of mirror-exit provenance events (design D2)."""

REASON_OPERATOR_RESOLVED_AMBIGUOUS = "operator_resolved_ambiguous"
"""Audit reason_code for operator-resolved same-day duplicate discharges."""

FIRST_APPLY_CAP = 50
"""First authorized canary: at most 50 items when no backfill batch exists."""

LATER_APPLY_CAP = 100
"""Later batches may rise to 100 only after at least one recorded batch."""

STALE_PAIR_BACKFILL_OPERATION = "stale-admission-pair-remediation"
"""Fixed provenance operation identifier of the targeted stale-pair apply.

RSDP-S4 records it inside the existing ``backfill`` provenance sub-payload
of every merge audit it creates. Those batches belong to a different
operation with its own five/twenty cap: they must never count as historical
backfill batches nor raise :func:`current_apply_cap`.
"""

AMBIGUOUS_DUPLICATE_BACKFILL_OPERATION = (
    "resolve-ambiguous-duplicate-discharges"
)
"""Fixed provenance operation identifier of operator-resolved duplicate exits."""

VARIANT_PENDING_DISCHARGE = "variant_a"
VARIANT_MIRROR_EXIT_TWIN = "variant_b"

AMBIGUOUS_EXCL_TWIN_SHAPE = "ambiguous_twin_shape"
AMBIGUOUS_EXCL_MISSING_DISCHARGE = "missing_discharge_record"
AMBIGUOUS_EXCL_MULTIPLE_DISCHARGES = "multiple_discharge_records"
AMBIGUOUS_EXCL_MISSING_SAIDA_EM = "missing_saida_em"
AMBIGUOUS_EXCL_INVALID_EXIT = "invalid_exit_datetime"
AMBIGUOUS_EXCL_INCOMPATIBLE_STATUS = "incompatible_discharge_status"

REVIEW_MULTIPLE_EPISODES = "multiple_episodes"
REVIEW_PAIR_SHAPE = "pair_shape"
REVIEW_STALE_CONFIRMATION = "stale_confirmation"
REVIEW_MISSING_SAIDA_EM = "missing_saida_em"
REVIEW_MIRROR_AMBIGUOUS = "mirror_ambiguous"
REVIEW_MIRROR_PATIENT_NOT_FOUND = "mirror_patient_not_found"

_RECONCILED_STATUSES = (
    RECONCILIATION_STATUS_RECONCILED,
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
)


class BackfillError(Exception):
    """Base class of the bounded backfill domain errors."""


class BackfillPreconditionError(BackfillError):
    """An apply precondition (limit/label/backup-ref/cap) is not met."""


class BackfillItemFailed(BackfillError):
    """One planned item no longer resolves as reconciled at apply time."""


class BackfillRollbackError(BackfillError):
    """Base class of the rollback domain errors."""


class BackfillRollbackNotFound(BackfillRollbackError):
    """The selector resolves to no batch or operation."""


class BackfillRollbackAmbiguous(BackfillRollbackError):
    """The selector resolves to more than one audit kind."""


class BackfillRollbackConflict(BackfillRollbackError):
    """A grouped item post-state diverged; the rollback wrote nothing."""


# ---------------------------------------------------------------------------
# Canary cap without new persistence: prior batches are counted by distinct
# batch_uuid across the two existing payload locations.
# ---------------------------------------------------------------------------


def _historical_backfill_payload(prefix: str) -> Q:
    """Rows whose provenance payload belongs to the general backfill cap.

    Historical payloads (``backfill.batch_uuid``/``item_order`` only) keep
    their previous interpretation: a missing ``operation`` key still counts.
    """
    excluded_operations = (
        STALE_PAIR_BACKFILL_OPERATION,
        AMBIGUOUS_DUPLICATE_BACKFILL_OPERATION,
    )
    return Q(**{f"{prefix}__operation__isnull": True}) | ~Q(
        **{f"{prefix}__operation__in": excluded_operations}
    )


def count_prior_backfill_batches() -> int:
    """Count distinct historical backfill batch UUIDs in the audit payloads.

    Batches recorded by the targeted stale-pair remediation carry a fixed
    operation marker inside the same provenance sub-payload; they are a
    separate operation and never raise the general backfill cap (design D2).
    """
    reconciliation_batches = set(
        ReconciliationEvent.objects.filter(
            details_json__backfill__batch_uuid__isnull=False,
        )
        .filter(_historical_backfill_payload("details_json__backfill"))
        .values_list("details_json__backfill__batch_uuid", flat=True)
    )
    merge_batches = set(
        AdmissionMergeOperation.objects.filter(
            relation_manifest__backfill__batch_uuid__isnull=False,
        )
        .filter(_historical_backfill_payload("relation_manifest__backfill"))
        .values_list("relation_manifest__backfill__batch_uuid", flat=True)
    )
    return len(reconciliation_batches | merge_batches)


def current_apply_cap() -> int:
    """50 for the first canary; 100 once at least one batch was recorded."""
    return FIRST_APPLY_CAP if count_prior_backfill_batches() == 0 else LATER_APPLY_CAP


# ---------------------------------------------------------------------------
# Pure plan objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DuplicateItem:
    """One source-confirmed open/closed pair pending merge."""

    canonical_id: int
    duplicate_id: int
    confirmation: AdmissionSourceConfirmation
    fingerprint: str


@dataclass(frozen=True)
class DischargeItem:
    """One discharge evidence row to replay via the online service."""

    record_id: int


@dataclass(frozen=True)
class MirrorExitItem:
    """One pending discharge row mirrored by a unique closed anchor.

    Apply emits the provenance event and closes the evidence without
    touching the admission; the backfill rollback restores the evidence.
    """

    record_id: int


@dataclass(frozen=True)
class DeathItem:
    """One death evidence row to replay via the online service."""

    record_id: int


PlanPayload = Union[DuplicateItem, DischargeItem, MirrorExitItem, DeathItem]


@dataclass(frozen=True)
class PlanItem:
    """One ordered backfill operation inside the merged plan."""

    order: int
    cohort: str
    payload: PlanPayload


@dataclass(frozen=True)
class CohortPlan:
    """Aggregate counts plus the bounded items of one cohort."""

    cohort: str
    total: int
    items: tuple[PlanItem, ...]

    @property
    def truncated(self) -> bool:
        return self.total > len(self.items)


@dataclass(frozen=True)
class BackfillPlan:
    """Pure plan: per-cohort counts, operation bounds and manual review."""

    cap: int
    limit: Optional[int]
    duplicates: CohortPlan
    discharges: CohortPlan
    mirror_exits: CohortPlan
    deaths: CohortPlan
    manual_review: dict[str, int]
    items: tuple[PlanItem, ...]


@dataclass(frozen=True)
class BackfillApplyResult:
    """Structural outcome of one bounded apply batch."""

    batch_uuid: uuid.UUID
    items: int
    applied: dict[str, int]


@dataclass(frozen=True)
class BatchRollbackResult:
    """Structural outcome of one atomic batch rollback."""

    batch_uuid: uuid.UUID
    reversed_items: int
    reversed: dict[str, int]


@dataclass(frozen=True)
class OperationRollbackResult:
    """Structural outcome of one single-operation rollback."""

    kind: str


# ---------------------------------------------------------------------------
# Cohort selection (reads only; never applies fuzzy fallbacks)
# ---------------------------------------------------------------------------


def _bahia_local_date(value: datetime) -> date:
    return value.astimezone(TZ_ADMISSION_IDENTITY).date()


def _duplicate_candidates() -> tuple[list[DuplicateItem], dict[str, int]]:
    """Discover source-confirmed open/closed pairs, oldest pk first.

    Candidates are groups of exactly two canonical admissions of one
    patient on one ``America/Bahia`` local admission date with one open
    and one closed row. The confirmation is scoped to the pair (the
    closed row's authoritative episode, captured when that row was last
    written by the source snapshot) and freshness requires the closed
    row's capture to postdate the open row's latest local change; a
    stale or unscopable pair is manual review, never applied.
    """
    review: dict[str, int] = defaultdict(int)
    groups: dict[tuple[int, date], list[Admission]] = defaultdict(list)
    rows = Admission.objects.filter(admission_date__isnull=False).order_by("pk")
    for admission in rows:
        if admission.admission_date is None:
            continue  # filtered above; kept explicit for type narrowing
        key = (admission.patient_id, _bahia_local_date(admission.admission_date))
        groups[key].append(admission)

    items: list[DuplicateItem] = []
    for (patient_id, local_date), members in groups.items():
        if len(members) == 1:
            continue
        if len(members) > 2:
            review[f"{COHORT_DUPLICATES}:{REVIEW_MULTIPLE_EPISODES}"] += len(members)
            continue
        older, newer = members
        if older.admission_date is None or newer.admission_date is None:
            continue  # unscopable without a known start (filtered above)
        closed, opened = (
            (older, newer) if older.discharge_date is not None else (newer, older)
        )
        if closed.discharge_date is None:  # two open rows: not a merge pair
            review[f"{COHORT_DUPLICATES}:{REVIEW_PAIR_SHAPE}"] += 2
            continue
        if closed.updated_at < opened.updated_at:
            review[f"{COHORT_DUPLICATES}:{REVIEW_STALE_CONFIRMATION}"] += 2
            continue
        confirmation = AdmissionSourceConfirmation(
            patient_record=(
                closed.source_patient_reference or f"patient-{patient_id}"
            ),
            local_admission_date=local_date,
            captured_at=closed.updated_at,
            failed=False,
            episodes=(
                SourceEpisode(
                    source_admission_key=closed.source_admission_key,
                    admission_start=closed.admission_date,
                    admission_end=closed.discharge_date,
                ),
            ),
        )
        eligibility = decide_merge_eligibility(confirmation=confirmation)
        if eligibility.decision != ELIGIBLE:
            review[f"{COHORT_DUPLICATES}:{eligibility.reason_code}"] += 2
            continue
        items.append(
            DuplicateItem(
                canonical_id=older.pk,
                duplicate_id=newer.pk,
                confirmation=confirmation,
                fingerprint=eligibility.fingerprint,
            )
        )
    items.sort(key=lambda item: (item.canonical_id, item.duplicate_id))
    return items, dict(review)


def _discharge_candidates() -> tuple[list[DischargeItem], dict[str, int]]:
    """Exact hospital discharges: valid ``saida_em`` plus a unique same-day
    canonical admission. Temporal-only or absent evidence is review-only."""
    review: dict[str, int] = defaultdict(int)
    items: list[DischargeItem] = []
    candidates = DischargeRecord.objects.exclude(
        reconciliation_status__in=_RECONCILED_STATUSES
    ).order_by("pk")
    for record in candidates:
        saida = record.saida_em
        if saida is not None and timezone.is_naive(saida):
            saida = timezone.make_aware(saida)
        if saida is None:
            review[f"{COHORT_DISCHARGES}:{REVIEW_MISSING_SAIDA_EM}"] += 1
            continue
        decision = decide_discharge_match(
            evidence=DischargeExitEvidence(
                patient_record=record.prontuario,
                exit_datetime=saida,
                admission_local_date=_parse_admission_date(record.data_internacao),
            )
        )
        if decision.status == RECONCILIATION_STATUS_RECONCILED:
            items.append(DischargeItem(record_id=record.pk))
        else:
            review[f"{COHORT_DISCHARGES}:{decision.status}"] += 1
    return items, dict(review)


def _death_candidates() -> tuple[list[DeathItem], dict[str, int]]:
    """Deaths with date-confirmed evidence: a complete datetime plus
    exactly one compatible admission, or a date-only death that uniquely
    matches one admission at ``America/Bahia`` local-date granularity
    (D1). Unparseable evidence stays pending; no hour is ever
    synthesized."""
    review: dict[str, int] = defaultdict(int)
    items: list[DeathItem] = []
    candidates = DeathRecord.objects.exclude(
        reconciliation_status__in=_RECONCILED_STATUSES
    ).order_by("pk")
    for record in candidates:
        exit_datetime = _parse_death_datetime(record.data_obito)
        if exit_datetime is not None:
            evidence = DischargeExitEvidence(
                patient_record=record.prontuario,
                exit_datetime=exit_datetime,
                match_by_period=True,
            )
        else:
            evidence = DischargeExitEvidence(
                patient_record=record.prontuario,
                exit_datetime=None,
                exit_local_date=_parse_death_date(record.data_obito),
                match_by_period=True,
            )
        decision = decide_discharge_match(evidence=evidence)
        if decision.status == RECONCILIATION_STATUS_RECONCILED:
            items.append(DeathItem(record_id=record.pk))
        else:
            review[f"{COHORT_DEATHS}:{decision.status}"] += 1
    return items, dict(review)


def _has_same_day_open_admission(
    *, patient: Patient, data_internacao: str
) -> bool:
    """True when the patient has a canonical open admission on the local date."""
    local_date = _parse_admission_date(data_internacao)
    if local_date is None:
        return False
    day_start, day_end = _bahia_day_bounds(
        datetime.combine(local_date, time.min, tzinfo=TZ_ADMISSION_IDENTITY)
    )
    return Admission.objects.filter(
        patient=patient,
        discharge_date__isnull=True,
        admission_date__gte=day_start,
        admission_date__lt=day_end,
    ).exists()


def _mirror_exit_candidates(
    *,
    exact_claimed_ids: set[int],
) -> tuple[list[MirrorExitItem], dict[str, int]]:
    """Mirror exits: pending rows corroborated by one closed anchor period.

    A pending ``DischargeRecord`` with a valid ``alta_em`` becomes a
    mirror item when its patient resolves uniquely and EXACTLY one
    closed canonical admission (default manager: ``merged_into`` null)
    satisfies ``admission_date <= alta_em <= discharge_date``. Rows the
    exact cohort already plans (``decide_discharge_match`` decided
    ``reconciled``) are never re-claimed here — the same ``record_id``
    can never be an item of both ``discharges`` and ``mirror_exits`` in
    one plan. Null ``alta_em`` rows never become mirror candidates and
    keep the existing discharge review accounting (rows without the
    effective exit stay under ``discharges:missing_saida_em``); rows
    whose patient does not resolve uniquely, or with more than one
    closed candidate in the window, are manual review with explicit
    mirror reasons.
    """
    review: dict[str, int] = defaultdict(int)
    items: list[MirrorExitItem] = []
    # Only genuinely pending evidence is eligible (design D1): review-status
    # rows (conflict/ambiguous/admission_not_found/...) must never be
    # silently converted into reconciled provenance events by the mirror
    # cohort — exactly pending, not merely "not reconciled".
    candidates = DischargeRecord.objects.filter(
        reconciliation_status=RECONCILIATION_STATUS_PENDING
    ).order_by("pk")
    for record in candidates:
        if record.pk in exact_claimed_ids:
            continue
        alta = record.alta_em
        if alta is not None and timezone.is_naive(alta):
            alta = timezone.make_aware(alta)
        if alta is None:
            continue
        patient = Patient.objects.filter(
            source_system="tasy",
            patient_source_key=record.prontuario,
        ).first()
        if patient is None:
            review[
                f"{COHORT_DISCHARGES}:{REVIEW_MIRROR_PATIENT_NOT_FOUND}"
            ] += 1
            continue
        closed = list(
            Admission.objects.filter(
                patient=patient,
                admission_date__lte=alta,
                discharge_date__isnull=False,
                discharge_date__gte=alta,
            ).order_by("admission_date", "pk")
        )
        if len(closed) > 1:
            review[f"{COHORT_DISCHARGES}:{REVIEW_MIRROR_AMBIGUOUS}"] += 1
            continue
        if len(closed) == 1:
            if _has_same_day_open_admission(
                patient=patient, data_internacao=record.data_internacao
            ):
                review[f"{COHORT_DISCHARGES}:{REVIEW_MIRROR_AMBIGUOUS}"] += 1
                continue
            items.append(MirrorExitItem(record_id=record.pk))
    items.sort(key=lambda item: item.record_id)
    return items, dict(review)


def build_backfill_plan(*, limit: Optional[int] = None) -> BackfillPlan:
    """Build the pure deterministic plan (no ORM writes).

    Cohorts execute in the mandated order — duplicates, exact hospital
    discharges, mirror exits, deaths with date-confirmed evidence — each
    in stable primary-key order; the limit applies to the merged plan
    before any write. Dry-run bounds the preview by the current canary
    cap when no explicit limit is given.
    """
    cap = current_apply_cap()
    bound = limit if limit is not None else cap
    duplicate_items, duplicate_review = _duplicate_candidates()
    discharge_items, discharge_review = _discharge_candidates()
    mirror_items, mirror_review = _mirror_exit_candidates(
        exact_claimed_ids={item.record_id for item in discharge_items},
    )
    death_items, death_review = _death_candidates()
    manual_review: dict[str, int] = {}
    for partial in (
        duplicate_review,
        discharge_review,
        mirror_review,
        death_review,
    ):
        for reason, count in partial.items():
            manual_review[reason] = count

    ordered: list[tuple[str, PlanPayload]] = []
    ordered += [(COHORT_DUPLICATES, item) for item in duplicate_items]
    ordered += [(COHORT_DISCHARGES, item) for item in discharge_items]
    ordered += [(COHORT_MIRROR_EXITS, item) for item in mirror_items]
    ordered += [(COHORT_DEATHS, item) for item in death_items]
    items = tuple(
        PlanItem(order=order, cohort=cohort, payload=payload)
        for order, (cohort, payload) in enumerate(ordered[:bound], start=1)
    )

    def cohort_plan(cohort: str, total: int) -> CohortPlan:
        return CohortPlan(
            cohort=cohort,
            total=total,
            items=tuple(item for item in items if item.cohort == cohort),
        )

    return BackfillPlan(
        cap=cap,
        limit=limit,
        duplicates=cohort_plan(COHORT_DUPLICATES, len(duplicate_items)),
        discharges=cohort_plan(COHORT_DISCHARGES, len(discharge_items)),
        mirror_exits=cohort_plan(COHORT_MIRROR_EXITS, len(mirror_items)),
        deaths=cohort_plan(COHORT_DEATHS, len(death_items)),
        manual_review=manual_review,
        items=items,
    )


# ---------------------------------------------------------------------------
# Bounded apply: one transaction per batch, online services only
# ---------------------------------------------------------------------------


def _mirror_exit_anchor(record: DischargeRecord) -> Optional[Admission]:
    """Re-resolve the unique closed anchor whose period mirrors the exit.

    Mirrors the planner window (``admission_date <= alta_em <=
    discharge_date``); zero or multiple closed candidates never apply.
    """
    alta = record.alta_em
    if alta is not None and timezone.is_naive(alta):
        alta = timezone.make_aware(alta)
    if alta is None:
        return None
    patient = Patient.objects.filter(
        source_system="tasy",
        patient_source_key=record.prontuario,
    ).first()
    if patient is None:
        return None
    closed = list(
        Admission.objects.filter(
            patient=patient,
            admission_date__lte=alta,
            discharge_date__isnull=False,
            discharge_date__gte=alta,
        ).order_by("admission_date", "pk")
    )
    if len(closed) == 1 and not _has_same_day_open_admission(
        patient=patient, data_internacao=record.data_internacao
    ):
        return closed[0]
    return None


def _apply_mirror_exit_item(*, record_id: int) -> None:
    """Emit the mirror provenance event and close the discharge evidence.

    The anchor admission already carries the mirrored ``discharge_date``
    from the source, so nothing on the Admission is mutated: the event is
    append-only provenance with ``reason_code="mirror_exit"`` and
    prior/new equal to the mirrored exit, and the evidence row joins the
    same bounded transaction. Any divergence at apply time (evidence no
    longer pending, or the unique closed anchor no longer resolving)
    raises so the whole batch rolls back with zero writes.
    """
    record = DischargeRecord.objects.get(pk=record_id)
    if record.reconciliation_status in _RECONCILED_STATUSES:
        raise BackfillItemFailed(
            f"mirror-exit evidence {record_id} resolved "
            f"'{record.reconciliation_status}' at apply time."
        )
    anchor = _mirror_exit_anchor(record)
    if anchor is None or anchor.discharge_date is None:
        raise BackfillItemFailed(
            f"mirror-exit evidence {record_id} no longer resolves to a "
            "unique closed anchor at apply time."
        )
    details: dict = {"admission_id": anchor.pk}
    active = current_backfill_payload()
    if active is not None:
        details["backfill"] = dict(active)
    ReconciliationEvent.objects.create(
        source_kind=EVIDENCE_SOURCE_DISCHARGE_RECORD,
        source_id=record.pk,
        admission=anchor,
        status=RECONCILIATION_STATUS_RECONCILED,
        exit_type=EXIT_HOSPITAL_DISCHARGE,
        reason_code=REASON_MIRROR_EXIT,
        prior_discharge_date=anchor.discharge_date,
        new_discharge_date=anchor.discharge_date,
        details_json=details,
    )
    record.admission = anchor
    record.reconciliation_status = RECONCILIATION_STATUS_RECONCILED
    record.reconciled_at = timezone.now()
    record.save(
        update_fields=["admission", "reconciliation_status", "reconciled_at"]
    )


def _execute_item(item: PlanItem) -> None:
    payload = item.payload
    if isinstance(payload, DuplicateItem):
        merge_admissions(
            first=Admission.all_objects.get(pk=payload.duplicate_id),
            second=Admission.all_objects.get(pk=payload.canonical_id),
            confirmation=payload.confirmation,
            expected_fingerprint=payload.fingerprint,
        )
    elif isinstance(payload, DischargeItem):
        status = reconcile_discharge_record(
            record=DischargeRecord.objects.get(pk=payload.record_id)
        )
        if status != RECONCILIATION_STATUS_RECONCILED:
            raise BackfillItemFailed(
                f"discharge evidence {payload.record_id} resolved '{status}' "
                "at apply time."
            )
    elif isinstance(payload, MirrorExitItem):
        _apply_mirror_exit_item(record_id=payload.record_id)
    else:
        status = reconcile_death_record(
            record=DeathRecord.objects.get(pk=payload.record_id)
        )
        if status != RECONCILIATION_STATUS_RECONCILED:
            raise BackfillItemFailed(
                f"death evidence {payload.record_id} resolved '{status}' "
                "at apply time."
            )


def apply_backfill_plan(*, plan: BackfillPlan) -> BackfillApplyResult:
    """Apply the bounded plan inside ONE transaction with batch linkage.

    Every item mutation goes through the online services while the
    ambient backfill payload stamps ``backfill.batch_uuid``/``item_order``
    into the newly created audit rows. Any item failure raises and the
    whole transaction rolls back with zero writes.
    """
    if plan.limit is None or plan.limit <= 0:
        raise BackfillPreconditionError("Apply requires a positive limit.")
    if plan.limit > plan.cap:
        raise BackfillPreconditionError(
            f"Apply limit {plan.limit} exceeds the canary cap of {plan.cap}."
        )
    batch_uuid = uuid.uuid4()
    applied = {cohort: 0 for cohort in COHORT_ORDER}
    with transaction.atomic():
        for item in plan.items:
            with backfill_batch_payload(
                {"batch_uuid": str(batch_uuid), "item_order": item.order}
            ):
                _execute_item(item)
            applied[item.cohort] += 1
    return BackfillApplyResult(
        batch_uuid=batch_uuid,
        items=len(plan.items),
        applied=applied,
    )


# ---------------------------------------------------------------------------
# Rollback: batch (two-phase, atomic, reverse order) and single operation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchItem:
    """One audit row grouped into a backfill batch."""

    order: int
    kind: str
    event: Optional[ReconciliationEvent] = None
    merge_operation: Optional[AdmissionMergeOperation] = None


def collect_backfill_batch_items(*, batch_uuid: uuid.UUID) -> list[BatchItem]:
    """Group the batch's items from the two payload locations, by order."""
    key = str(batch_uuid)
    items: list[BatchItem] = []
    for event in ReconciliationEvent.objects.filter(
        details_json__backfill__batch_uuid=key
    ):
        items.append(
            BatchItem(
                order=int(event.details_json["backfill"]["item_order"]),
                kind=KIND_RECONCILIATION_EVENT,
                event=event,
            )
        )
    for operation in AdmissionMergeOperation.objects.filter(
        relation_manifest__backfill__batch_uuid=key
    ):
        items.append(
            BatchItem(
                order=int(operation.relation_manifest["backfill"]["item_order"]),
                kind=KIND_MERGE_OPERATION,
                merge_operation=operation,
            )
        )
    items.sort(key=lambda item: item.order)
    return items


def _validate_batch_post_states(items: list[BatchItem]) -> None:
    """Phase 1 (read-only): every grouped item must still match its
    recorded post-state; any conflict aborts before any mutation."""
    conflicts = 0
    for item in items:
        if item.kind == KIND_MERGE_OPERATION:
            operation = item.merge_operation
            if operation is None:
                conflicts += 1
                continue
            if operation.rolled_back_at is not None:
                conflicts += 1
                continue
            still_merged = Admission.all_objects.filter(
                pk=operation.merged_admission_id,
                merged_into_id=operation.canonical_admission_id,
            ).exists()
            if not still_merged:
                conflicts += 1
            continue
        event = item.event
        if event is None:
            conflicts += 1
            continue
        if event.details_json.get("rollback_of"):
            conflicts += 1
        elif event.status != RECONCILIATION_STATUS_RECONCILED:
            conflicts += 1
        elif event.admission_id is None:
            conflicts += 1
        else:
            admission = Admission.all_objects.filter(pk=event.admission_id).first()
            if admission is None or admission.discharge_date != event.new_discharge_date:
                conflicts += 1
    if conflicts:
        raise BackfillRollbackConflict(
            f"{conflicts} of {len(items)} batch items no longer match the "
            "recorded post-state; rollback aborted with zero writes."
        )


def _restore_mirror_exit_evidence(*, event: ReconciliationEvent) -> None:
    """Restore the mirror evidence inside the rollback transaction (D5).

    Called right after ``reverse_reconciliation`` appended the inverse
    event. Only mirror-exit provenance events restore their evidence
    (discriminated by ``reason_code="mirror_exit"``); the discharge row
    is resolved by ``source_kind``/``source_id`` and returned to its
    pre-apply shape (``pending``, ``reconciled_at`` cleared, admission
    link dropped) in the SAME transaction as the inverse event.
    """
    if event.reason_code != REASON_MIRROR_EXIT:
        return
    if event.source_kind != EVIDENCE_SOURCE_DISCHARGE_RECORD:
        return
    record = DischargeRecord.objects.filter(pk=event.source_id).first()
    if record is None:
        raise BackfillRollbackConflict(
            f"Mirror-exit evidence {event.source_id} no longer exists; "
            "rollback aborted with zero writes."
        )
    record.admission = None
    record.reconciliation_status = RECONCILIATION_STATUS_PENDING
    record.reconciled_at = None
    record.save(
        update_fields=["admission", "reconciliation_status", "reconciled_at"]
    )


def _restore_death_exit_evidence(*, event: ReconciliationEvent) -> None:
    """Restore the death evidence inside the rollback transaction (R3).

    Called right after ``reverse_reconciliation`` appended the inverse
    event. Only death-evidence closures restore their evidence
    (discriminated by ``source_kind="death_record"``); the death row is
    resolved by ``source_id`` and returned to its pre-apply shape (the
    exact recorded prior status, ``reconciled_at`` cleared, admission
    link dropped) in the SAME transaction as the inverse event
    (D6). Events written before the apply recorded the prior status
    carry no key and fall back to ``pending`` (legacy).
    ``obito_em`` is untouched: the apply only rewrites the
    deterministic parse of the raw ``data_obito`` string, never
    synthesized linkage state.
    """
    if event.source_kind != EVIDENCE_SOURCE_DEATH_RECORD:
        return
    record = DeathRecord.objects.filter(pk=event.source_id).first()
    if record is None:
        raise BackfillRollbackConflict(
            f"Death evidence {event.source_id} no longer exists; "
            "rollback aborted with zero writes."
        )
    prior_status = event.details_json.get(EVIDENCE_PRIOR_STATUS_DETAILS_KEY)
    if not isinstance(prior_status, str) or not prior_status:
        prior_status = RECONCILIATION_STATUS_PENDING
    record.admission = None
    record.reconciliation_status = prior_status
    record.reconciled_at = None
    record.save(
        update_fields=["admission", "reconciliation_status", "reconciled_at"]
    )


def _restore_operator_resolved_evidence(*, event: ReconciliationEvent) -> None:
    """Restore Variant A discharge evidence on rollback; leave Variant B intact.

    Variant A records ``evidence_prior_status="pending"`` because it
    transitioned the ``DischargeRecord`` from ``pending`` to ``reconciled``
    on ``O``. Variant B leaves the ``DischargeRecord`` linked to ``C`` via
    ``mirror_exit`` and omits ``evidence_prior_status``, so rollback
    reopens ``O`` without disturbing the pre-existing ``mirror_exit`` row.
    """
    if event.reason_code != REASON_OPERATOR_RESOLVED_AMBIGUOUS:
        return
    if event.source_kind != EVIDENCE_SOURCE_DISCHARGE_RECORD:
        return
    prior_status = event.details_json.get(EVIDENCE_PRIOR_STATUS_DETAILS_KEY)
    if prior_status != RECONCILIATION_STATUS_PENDING:
        return
    record = DischargeRecord.objects.filter(pk=event.source_id).first()
    if record is None or record.admission_id != event.admission_id:
        raise BackfillRollbackConflict(
            f"Operator-resolved evidence {event.source_id} diverged; "
            "rollback aborted with zero writes."
        )
    record.admission = None
    record.reconciliation_status = RECONCILIATION_STATUS_PENDING
    record.reconciled_at = None
    record.save(
        update_fields=["admission", "reconciliation_status", "reconciled_at"]
    )


def rollback_backfill_batch(*, batch_uuid: uuid.UUID) -> BatchRollbackResult:
    """Reverse a whole backfill batch atomically in reverse item order.

    Phase 1 validates every post-state read-only; phase 2 reverses all
    items inside ONE transaction — any conflict rolls back everything
    with zero writes. Inverse reconciliation events and the sanctioned
    merge rollback marks are appended, linked to the same batch UUID.
    """
    items = collect_backfill_batch_items(batch_uuid=batch_uuid)
    if not items:
        raise BackfillRollbackNotFound(
            "No backfill batch resolves for the given batch UUID."
        )
    _validate_batch_post_states(items)
    reversed_counts = {KIND_RECONCILIATION_EVENT: 0, KIND_MERGE_OPERATION: 0}
    with transaction.atomic():
        for item in reversed(items):
            with backfill_batch_payload(
                {"batch_uuid": str(batch_uuid), "item_order": item.order}
            ):
                if item.kind == KIND_MERGE_OPERATION:
                    if item.merge_operation is None:
                        raise BackfillRollbackConflict(
                            "Batch item payload is inconsistent; rollback "
                            "aborted with zero writes."
                        )
                    operation = AdmissionMergeOperation.objects.get(
                        pk=item.merge_operation.pk
                    )
                    rollback_admission_merge(operation=operation)
                else:
                    if item.event is None:
                        raise BackfillRollbackConflict(
                            "Batch item payload is inconsistent; rollback "
                            "aborted with zero writes."
                        )
                    reverse_reconciliation(event=item.event)
                    _restore_mirror_exit_evidence(event=item.event)
                    _restore_death_exit_evidence(event=item.event)
                    _restore_operator_resolved_evidence(event=item.event)
            reversed_counts[item.kind] += 1
    return BatchRollbackResult(
        batch_uuid=batch_uuid,
        reversed_items=len(items),
        reversed=reversed_counts,
    )


def rollback_single_operation(
    *, operation_uuid: uuid.UUID
) -> OperationRollbackResult:
    """Reverse exactly one online operation by its operation UUID.

    The operation namespace (reconciliation events and merge operations)
    is disjoint from the batch namespace (backfill payload linkage), so a
    selector can never be mistaken for a batch. A reconciliation-event
    rollback runs its inverse event and the evidence restores
    (mirror-exit or death) inside ONE transaction (P1-1): a failure after
    the inverse event aborts with zero writes instead of leaving a stuck
    half-rollback.
    """
    event = ReconciliationEvent.objects.filter(operation_uuid=operation_uuid).first()
    merge_operation = AdmissionMergeOperation.objects.filter(
        operation_uuid=operation_uuid
    ).first()
    if event is not None and merge_operation is not None:
        raise BackfillRollbackAmbiguous(
            "The operation UUID resolves ambiguously to both a reconciliation "
            "event and a merge operation."
        )
    if event is not None:
        # ONE transaction for the inverse event AND the evidence restore:
        # reverse_reconciliation opens its own atomic block, so a failure in
        # the restore must not leave a committed inverse event behind (a
        # half-rollback the re-run would then block as rollback_of).
        with transaction.atomic():
            reverse_reconciliation(event=event)
            _restore_mirror_exit_evidence(event=event)
            _restore_death_exit_evidence(event=event)
            _restore_operator_resolved_evidence(event=event)
        return OperationRollbackResult(kind=KIND_RECONCILIATION_EVENT)
    if merge_operation is not None:
        rollback_admission_merge(operation=merge_operation)
        return OperationRollbackResult(kind=KIND_MERGE_OPERATION)
    raise BackfillRollbackNotFound(
        "No reconciliation event or merge operation resolves for the "
        "given operation UUID."
    )


# ---------------------------------------------------------------------------
# Operator resolution of ambiguous duplicate discharges (Variants A & B)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AmbiguousDuplicateItem:
    """One eligible open admission paired with a same-day closed twin."""

    order: int
    variant: str
    open_admission_id: int
    closed_admission_id: int
    discharge_record_id: int
    patient_id: int
    source_system: str
    local_admission_date: date


@dataclass(frozen=True)
class AmbiguousDuplicatePlan:
    """Pure plan for resolve_ambiguous_duplicate_discharges."""

    limit: Optional[int]
    eligible: int
    variant_a: int
    variant_b: int
    excluded: int
    exclusions: dict[str, int]
    items: tuple[AmbiguousDuplicateItem, ...]


@dataclass(frozen=True)
class AmbiguousDuplicateApplyResult:
    """Structural outcome of one bounded operator resolution batch."""

    batch_uuid: Optional[uuid.UUID]
    items: int
    variant_a: int
    variant_b: int


def _has_live_mirror_exit_event(*, record_id: int, admission_id: int) -> bool:
    """True when the record has a non-rolled-back mirror_exit event on C."""
    mirror_uuids = [
        str(op_uuid)
        for op_uuid in ReconciliationEvent.objects.filter(
            source_kind=EVIDENCE_SOURCE_DISCHARGE_RECORD,
            source_id=record_id,
            admission_id=admission_id,
            status=RECONCILIATION_STATUS_RECONCILED,
            reason_code=REASON_MIRROR_EXIT,
        ).values_list("operation_uuid", flat=True)
    ]
    if not mirror_uuids:
        return False
    rolled_back = set(
        ReconciliationEvent.objects.filter(
            details_json__rollback_of__in=mirror_uuids
        ).values_list("details_json__rollback_of", flat=True)
    )
    return any(op_uuid not in rolled_back for op_uuid in mirror_uuids)


def _classify_discharge_variant(
    *,
    record: DischargeRecord,
    open_adm: Admission,
    closed_adm: Admission,
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(variant, None)`` when eligible or ``(None, reason)``."""
    saida = record.saida_em
    if saida is not None and timezone.is_naive(saida):
        saida = timezone.make_aware(saida)
    if saida is None:
        return None, AMBIGUOUS_EXCL_MISSING_SAIDA_EM
    if open_adm.admission_date is None or saida < open_adm.admission_date:
        return None, AMBIGUOUS_EXCL_INVALID_EXIT
    if (
        record.reconciliation_status == RECONCILIATION_STATUS_PENDING
        and record.admission_id is None
    ):
        return VARIANT_PENDING_DISCHARGE, None
    if (
        record.reconciliation_status == RECONCILIATION_STATUS_RECONCILED
        and record.admission_id == closed_adm.pk
        and _has_live_mirror_exit_event(
            record_id=record.pk, admission_id=closed_adm.pk
        )
    ):
        return VARIANT_MIRROR_EXIT_TWIN, None
    return None, AMBIGUOUS_EXCL_INCOMPATIBLE_STATUS


def build_ambiguous_duplicate_plan(
    *, limit: Optional[int] = None
) -> AmbiguousDuplicatePlan:
    """Plan open admissions with a same-day closed twin and matching discharge."""
    open_admissions = list(
        Admission.objects.filter(
            discharge_date__isnull=True,
            admission_date__isnull=False,
            source_system="tasy",
            patient__source_system="tasy",
        )
        .select_related("patient")
        .order_by("pk")
    )
    if not open_admissions:
        return AmbiguousDuplicatePlan(
            limit=limit,
            eligible=0,
            variant_a=0,
            variant_b=0,
            excluded=0,
            exclusions={},
            items=(),
        )

    patient_ids = {adm.patient_id for adm in open_admissions}
    patient_keys = {
        adm.patient_id: adm.patient.patient_source_key
        for adm in open_admissions
    }
    groups: dict[tuple[int, date], list[Admission]] = defaultdict(list)
    for adm in Admission.objects.filter(
        patient_id__in=patient_ids,
        source_system="tasy",
        admission_date__isnull=False,
    ).order_by("pk"):
        if adm.admission_date is None:
            continue
        groups[(adm.patient_id, _bahia_local_date(adm.admission_date))].append(
            adm
        )

    discharges_by_key: dict[tuple[str, date], list[DischargeRecord]] = (
        defaultdict(list)
    )
    for record in DischargeRecord.objects.filter(
        prontuario__in=set(patient_keys.values())
    ).order_by("pk"):
        parsed_date = _parse_admission_date(record.data_internacao)
        if parsed_date is not None:
            discharges_by_key[(record.prontuario, parsed_date)].append(record)

    candidate_groups: list[
        tuple[int, int, date, list[Admission], list[Admission]]
    ] = []
    for (patient_id, local_date), members in groups.items():
        open_members = [m for m in members if m.discharge_date is None]
        closed_members = [m for m in members if m.discharge_date is not None]
        if not open_members or not closed_members:
            continue
        candidate_groups.append(
            (open_members[0].pk, patient_id, local_date, open_members, closed_members)
        )
    candidate_groups.sort(key=lambda entry: entry[0])

    exclusions: dict[str, int] = defaultdict(int)
    raw_eligible: list[AmbiguousDuplicateItem] = []
    for _, patient_id, local_date, open_members, closed_members in candidate_groups:
        if len(open_members) != 1 or len(closed_members) != 1:
            exclusions[AMBIGUOUS_EXCL_TWIN_SHAPE] += len(open_members)
            continue
        open_adm = open_members[0]
        closed_adm = closed_members[0]
        matching_records = discharges_by_key.get(
            (patient_keys[patient_id], local_date), []
        )
        if not matching_records:
            exclusions[AMBIGUOUS_EXCL_MISSING_DISCHARGE] += 1
            continue
        if len(matching_records) > 1:
            exclusions[AMBIGUOUS_EXCL_MULTIPLE_DISCHARGES] += 1
            continue
        record = matching_records[0]
        variant, refusal = _classify_discharge_variant(
            record=record, open_adm=open_adm, closed_adm=closed_adm
        )
        if variant is None:
            exclusions[refusal or AMBIGUOUS_EXCL_INCOMPATIBLE_STATUS] += 1
            continue
        raw_eligible.append(
            AmbiguousDuplicateItem(
                order=0,
                variant=variant,
                open_admission_id=open_adm.pk,
                closed_admission_id=closed_adm.pk,
                discharge_record_id=record.pk,
                patient_id=patient_id,
                source_system="tasy",
                local_admission_date=local_date,
            )
        )

    bounded = raw_eligible[:limit] if limit is not None else raw_eligible
    items = tuple(
        AmbiguousDuplicateItem(
            order=idx,
            variant=item.variant,
            open_admission_id=item.open_admission_id,
            closed_admission_id=item.closed_admission_id,
            discharge_record_id=item.discharge_record_id,
            patient_id=item.patient_id,
            source_system=item.source_system,
            local_admission_date=item.local_admission_date,
        )
        for idx, item in enumerate(bounded, start=1)
    )
    variant_a = sum(
        1 for item in raw_eligible if item.variant == VARIANT_PENDING_DISCHARGE
    )
    variant_b = sum(
        1 for item in raw_eligible if item.variant == VARIANT_MIRROR_EXIT_TWIN
    )
    return AmbiguousDuplicatePlan(
        limit=limit,
        eligible=len(raw_eligible),
        variant_a=variant_a,
        variant_b=variant_b,
        excluded=sum(exclusions.values()),
        exclusions=dict(exclusions),
        items=items,
    )


def _revalidate_ambiguous_item_locked(
    *,
    item: AmbiguousDuplicateItem,
) -> tuple[Admission, DischargeRecord, datetime]:
    """Lock same-day admissions + discharge record and revalidate invariants."""
    day_start, day_end = _bahia_day_bounds(
        datetime.combine(
            item.local_admission_date, time.min, tzinfo=TZ_ADMISSION_IDENTITY
        )
    )
    same_day_canonical = [
        adm
        for adm in Admission.all_objects.select_for_update()
        .filter(
            patient_id=item.patient_id,
            source_system=item.source_system,
            admission_date__gte=day_start,
            admission_date__lt=day_end,
        )
        .order_by("pk")
        if adm.merged_into_id is None
    ]
    open_rows = [adm for adm in same_day_canonical if adm.discharge_date is None]
    closed_rows = [
        adm for adm in same_day_canonical if adm.discharge_date is not None
    ]
    if len(open_rows) != 1 or len(closed_rows) != 1:
        raise BackfillItemFailed(
            f"Ambiguous item {item.open_admission_id} twin shape changed "
            "under row locks."
        )
    locked_open = open_rows[0]
    locked_closed = closed_rows[0]
    if (
        locked_open.pk != item.open_admission_id
        or locked_closed.pk != item.closed_admission_id
    ):
        raise BackfillItemFailed(
            f"Ambiguous item {item.open_admission_id} twin identities changed "
            "under row locks."
        )

    locked_record = (
        DischargeRecord.objects.select_for_update()
        .filter(pk=item.discharge_record_id)
        .first()
    )
    patient_key = (
        Patient.objects.filter(pk=item.patient_id)
        .values_list("patient_source_key", flat=True)
        .first()
    )
    if (
        locked_record is None
        or patient_key is None
        or locked_record.prontuario != patient_key
        or _parse_admission_date(locked_record.data_internacao)
        != item.local_admission_date
    ):
        raise BackfillItemFailed(
            f"Discharge evidence {item.discharge_record_id} no longer matches "
            "under row locks."
        )

    variant, refusal = _classify_discharge_variant(
        record=locked_record,
        open_adm=locked_open,
        closed_adm=locked_closed,
    )
    if variant != item.variant:
        raise BackfillItemFailed(
            f"Discharge evidence {item.discharge_record_id} failed lock-time "
            f"revalidation ({refusal or variant})."
        )
    saida = locked_record.saida_em
    if saida is not None and timezone.is_naive(saida):
        saida = timezone.make_aware(saida)
    if saida is None:
        raise BackfillItemFailed(
            f"Discharge evidence {item.discharge_record_id} lacks saida_em."
        )
    return locked_open, locked_record, saida


def apply_ambiguous_duplicate_plan(
    *,
    plan: AmbiguousDuplicatePlan,
    label: str,
    backup_ref: str,
) -> AmbiguousDuplicateApplyResult:
    """Apply bounded operator-resolved duplicate discharges in one transaction."""
    if plan.limit is None or plan.limit <= 0:
        raise BackfillPreconditionError("Apply requires a positive limit.")
    if not label.strip():
        raise BackfillPreconditionError("Apply requires a non-empty label.")
    if not backup_ref.strip():
        raise BackfillPreconditionError(
            "Apply requires a non-empty backup_ref."
        )
    if not plan.items:
        return AmbiguousDuplicateApplyResult(
            batch_uuid=None,
            items=0,
            variant_a=0,
            variant_b=0,
        )

    batch_uuid = uuid.uuid4()
    applied_a = 0
    applied_b = 0
    with transaction.atomic():
        for item in plan.items:
            locked_open, locked_record, saida = _revalidate_ambiguous_item_locked(
                item=item
            )
            decision = DischargeMatchDecision(
                status=RECONCILIATION_STATUS_RECONCILED,
                admission=locked_open,
                match_reason=MATCH_UNIQUE_LOCAL_DATE,
                candidate_count=1,
                exit_type=EXIT_HOSPITAL_DISCHARGE,
                reason_code=REASON_OPERATOR_RESOLVED_AMBIGUOUS,
            )
            prior_status = (
                RECONCILIATION_STATUS_PENDING
                if item.variant == VARIANT_PENDING_DISCHARGE
                else None
            )
            with backfill_batch_payload(
                {
                    "batch_uuid": str(batch_uuid),
                    "item_order": item.order,
                    "operation": AMBIGUOUS_DUPLICATE_BACKFILL_OPERATION,
                    "label": label.strip(),
                    "backup_ref": backup_ref.strip(),
                }
            ):
                status = apply_discharge_exit(
                    decision=decision,
                    exit_datetime=saida,
                    exit_type=EXIT_HOSPITAL_DISCHARGE,
                    source_kind=EVIDENCE_SOURCE_DISCHARGE_RECORD,
                    source_id=locked_record.pk,
                    evidence_prior_status=prior_status,
                    reason_code=REASON_OPERATOR_RESOLVED_AMBIGUOUS,
                )
            if status != RECONCILIATION_STATUS_RECONCILED:
                raise BackfillItemFailed(
                    f"Admission {locked_open.pk} resolved '{status}' at apply."
                )
            if item.variant == VARIANT_PENDING_DISCHARGE:
                locked_record.admission = locked_open
                locked_record.reconciliation_status = (
                    RECONCILIATION_STATUS_RECONCILED
                )
                locked_record.reconciled_at = timezone.now()
                locked_record.save(
                    update_fields=[
                        "admission",
                        "reconciliation_status",
                        "reconciled_at",
                    ]
                )
                applied_a += 1
            else:
                applied_b += 1

    return AmbiguousDuplicateApplyResult(
        batch_uuid=batch_uuid,
        items=len(plan.items),
        variant_a=applied_a,
        variant_b=applied_b,
    )
