"""Atomic rollback of the merge and its recorded suspicion-case transitions.

Covers design D6 (RSDP-S3): the merge rollback restores the cases resolved by
the opt-in merge together with the admissions and their relations, refuses the
whole operation on any drift of the audited case boundary (new, removed,
reparented or altered case), and keeps the legacy behavior for payloads
without the transition section. Batch rollback keeps its all-or-nothing
contract even when one item's case boundary drifted, and the real management
command is exercised against the isolated test database. All fixtures are
synthetic; no production source is ever contacted.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import CommandError, call_command

from apps.ingestion.models import IngestionRun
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
    AdmissionSourceAlias,
    Patient,
    StaleAdmissionCase,
)
from apps.patients.reconciliation import backfill_batch_payload

TZ_LOCAL = ZoneInfo("America/Bahia")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


def _census_run() -> IngestionRun:
    from django.utils import timezone

    return IngestionRun.objects.create(
        status="succeeded",
        intent="census_extraction",
        queued_at=timezone.now(),
        processing_started_at=timezone.now(),
    )


def _make_patient(key: str) -> Patient:
    return Patient.objects.create(
        patient_source_key=key,
        source_system="tasy",
        name=f"PACIENTE {key}",
    )


def _make_admission(
    patient: Patient,
    key: str,
    start: str,
    end: str | None = None,
) -> Admission:
    return Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=key,
        admission_date=_dt(start),
        discharge_date=_dt(end) if end else None,
        source_patient_reference=f"PRONT-{key}",
    )


def _open_case(admission: Admission) -> StaleAdmissionCase:
    run = _census_run()
    return StaleAdmissionCase.objects.create(
        admission=admission,
        first_absence_run=run,
        first_absence_at=_dt("2026-05-04T10:00:00"),
        last_absence_run=run,
        last_absence_at=_dt("2026-05-04T11:00:00"),
    )


def _resolved_case(
    admission: Admission, when: str = "2026-04-30T09:00:00"
) -> StaleAdmissionCase:
    """A suspicion case already resolved before the merge is executed."""
    case = _open_case(admission)
    case.resolved_at = _dt(when)
    case.resolution_reason = StaleAdmissionCase.ResolutionReason.REAPPEARED
    case.save(
        update_fields=["resolved_at", "resolution_reason", "updated_at"]
    )
    case.refresh_from_db()
    return case


def _confirmation() -> AdmissionSourceConfirmation:
    return AdmissionSourceConfirmation(
        patient_record="P_ROLLBACK_1",
        local_admission_date=datetime.fromisoformat("2026-05-01").date(),
        captured_at=_dt("2026-05-04T12:00:00"),
        failed=False,
        episodes=(
            SourceEpisode(
                source_admission_key="ADM_SOURCE",
                admission_start=_dt("2026-05-01T08:00:00"),
                admission_end=_dt("2026-05-03T10:00:00"),
            ),
        ),
    )


def _merge(
    first: Admission,
    second: Admission,
    *,
    resolve_stale_cases: bool = True,
) -> AdmissionMergeOperation:
    confirmation = _confirmation()
    result = merge_admissions(
        first=first,
        second=second,
        confirmation=confirmation,
        expected_fingerprint=source_confirmation_fingerprint(confirmation),
        resolve_stale_cases=resolve_stale_cases,
    )
    return AdmissionMergeOperation.objects.get(
        operation_uuid=result.operation_uuid
    )


def _pair(key: str = "1") -> tuple[Patient, Admission, Admission]:
    """Open row first: the open episode is the oldest canonical row."""
    patient = _make_patient(f"P_ROLLBACK_{key}")
    open_row = _make_admission(
        patient, f"ADM_OPEN_{key}", "2026-05-01T08:00:00"
    )
    closed_row = _make_admission(
        patient,
        f"ADM_CLOSED_{key}",
        "2026-05-01T08:00:00",
        "2026-05-03T10:00:00",
    )
    AdmissionSourceAlias.objects.create(
        admission=closed_row, source_system="tasy", alias_key=f"ADM_OLD_{key}"
    )
    return patient, open_row, closed_row


def _structural_state(operation: AdmissionMergeOperation) -> dict:
    """Identity-free structural snapshot of the pair and its cases."""
    canonical = Admission.all_objects.get(pk=operation.canonical_admission_id)
    merged = Admission.all_objects.get(pk=operation.merged_admission_id)
    operation.refresh_from_db()
    return {
        "canonical": (
            canonical.admission_date,
            canonical.discharge_date,
            canonical.ward,
            canonical.bed,
            canonical.merged_into_id,
        ),
        "merged": (
            merged.admission_date,
            merged.discharge_date,
            merged.merged_into_id,
        ),
        "cases": tuple(
            StaleAdmissionCase.objects.order_by("pk").values_list(
                "pk", "admission_id", "resolved_at", "resolution_reason"
            )
        ),
        "aliases": tuple(
            AdmissionSourceAlias.objects.order_by("pk").values_list(
                "pk", "admission_id", "alias_key"
            )
        ),
        "rolled_back_at": operation.rolled_back_at,
    }


def _merge_pair_in_batch(
    batch_uuid: uuid.UUID, order: int, key: str
) -> tuple[AdmissionMergeOperation, StaleAdmissionCase, tuple]:
    patient, open_row, closed_row = _pair(key)
    case = _open_case(open_row)
    before = (case.resolved_at, case.resolution_reason, case.updated_at)
    confirmation = _confirmation()
    with backfill_batch_payload(
        {"batch_uuid": str(batch_uuid), "item_order": order}
    ):
        result = merge_admissions(
            first=closed_row,
            second=open_row,
            confirmation=confirmation,
            expected_fingerprint=source_confirmation_fingerprint(confirmation),
            resolve_stale_cases=True,
        )
    return (
        AdmissionMergeOperation.objects.get(
            operation_uuid=result.operation_uuid
        ),
        case,
        before,
    )


def _rollback_batch(batch_uuid: uuid.UUID) -> None:
    call_command(
        "rollback_admission_reconciliation", batch=str(batch_uuid)
    )


# ---------------------------------------------------------------------------
# R4: restore case and admissions together
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRollbackRestoresCases:
    def test_rollback_restores_cases_and_merge_together(self) -> None:
        patient, open_row, closed_row = _pair()
        open_case = _open_case(open_row)
        closed_case = _open_case(closed_row)
        before = {
            case.pk: (
                case.resolved_at,
                case.resolution_reason,
                case.updated_at,
            )
            for case in (open_case, closed_case)
        }
        operation = _merge(first=closed_row, second=open_row)
        for case in (open_case, closed_case):
            case.refresh_from_db()
            assert case.resolved_at is not None

        result = rollback_admission_merge(operation=operation)

        assert result.reverted_relations["stale_cases"] == 2
        for case in (open_case, closed_case):
            case.refresh_from_db()
            assert (
                case.resolved_at,
                case.resolution_reason,
                case.updated_at,
            ) == before[case.pk]
        open_row.refresh_from_db()
        closed_row.refresh_from_db()
        assert open_row.discharge_date is None
        assert closed_row.merged_into_id is None
        assert closed_row.discharge_date == _dt("2026-05-03T10:00:00")
        assert set(
            AdmissionSourceAlias.objects.filter(
                admission=closed_row
            ).values_list("alias_key", flat=True)
        ) == {"ADM_OLD_1"}
        operation.refresh_from_db()
        assert operation.rolled_back_at is not None

    def test_previously_resolved_case_is_restored_untouched(self) -> None:
        _, open_row, closed_row = _pair()
        open_case = _open_case(open_row)
        resolved_case = _resolved_case(closed_row)
        preserved = (
            resolved_case.resolved_at,
            resolved_case.resolution_reason,
            resolved_case.updated_at,
        )
        operation = _merge(first=closed_row, second=open_row)

        result = rollback_admission_merge(operation=operation)

        # Only the case this merge resolved is restored; the boundary of an
        # untouched case is verified, not rewritten.
        assert result.reverted_relations["stale_cases"] == 1
        resolved_case.refresh_from_db()
        open_case.refresh_from_db()
        assert (
            resolved_case.resolved_at,
            resolved_case.resolution_reason,
            resolved_case.updated_at,
        ) == preserved
        assert resolved_case.admission_id == closed_row.pk
        assert open_case.resolved_at is None

    def test_legacy_payload_rollback_keeps_legacy_behavior(self) -> None:
        patient, open_row, closed_row = _pair()
        case = _open_case(closed_row)
        operation = _merge(
            first=closed_row, second=open_row, resolve_stale_cases=False
        )
        case.refresh_from_db()
        assert case.resolved_at is None

        rollback_admission_merge(operation=operation)

        case.refresh_from_db()
        assert case.resolved_at is None
        assert case.resolution_reason == ""
        closed_row.refresh_from_db()
        assert closed_row.merged_into_id is None
        operation.refresh_from_db()
        assert operation.rolled_back_at is not None


# ---------------------------------------------------------------------------
# R4: drift blocks the whole rollback
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRollbackRefusesDrift:
    def _assert_blocked_without_reversal(
        self, operation: AdmissionMergeOperation
    ) -> None:
        state_before = _structural_state(operation)
        with pytest.raises(MergeRollbackBlocked):
            rollback_admission_merge(operation=operation)
        assert _structural_state(operation) == state_before

    def test_altered_case_blocks_rollback(self) -> None:
        _, open_row, closed_row = _pair()
        case = _open_case(open_row)
        operation = _merge(first=closed_row, second=open_row)
        case.refresh_from_db()
        case.resolved_at = _dt("2026-06-01T00:00:00")
        case.save(update_fields=["resolved_at", "updated_at"])

        self._assert_blocked_without_reversal(operation)

    def test_new_case_on_the_pair_blocks_rollback(self) -> None:
        _, open_row, closed_row = _pair()
        _open_case(open_row)
        operation = _merge(first=closed_row, second=open_row)
        _open_case(open_row)

        self._assert_blocked_without_reversal(operation)

    def test_removed_case_blocks_rollback(self) -> None:
        _, open_row, closed_row = _pair()
        case = _open_case(open_row)
        operation = _merge(first=closed_row, second=open_row)
        case.delete()

        self._assert_blocked_without_reversal(operation)

    def test_reparented_case_blocks_rollback(self) -> None:
        patient, open_row, closed_row = _pair()
        case = _open_case(open_row)
        operation = _merge(first=closed_row, second=open_row)
        third = _make_admission(patient, "ADM_THIRD", "2026-06-01T08:00:00")
        case.refresh_from_db()
        case.admission = third
        case.save(update_fields=["admission"])

        self._assert_blocked_without_reversal(operation)

    def test_reparented_previously_resolved_case_blocks_rollback(self) -> None:
        _, open_row, closed_row = _pair()
        resolved_case = _resolved_case(closed_row)
        operation = _merge(first=closed_row, second=open_row)
        # Reparented inside the pair: the audited set of case IDs is
        # unchanged, so only the recorded ownership can detect the drift.
        resolved_case.admission = open_row
        resolved_case.save(update_fields=["admission"])

        self._assert_blocked_without_reversal(operation)

    def test_altered_previously_resolved_case_blocks_rollback(self) -> None:
        _, open_row, closed_row = _pair()
        resolved_case = _resolved_case(closed_row)
        operation = _merge(first=closed_row, second=open_row)
        # Altering the case without touching its ID or ownership: only the
        # recorded post-merge state can detect the drift.
        resolved_case.resolution_reason = (
            StaleAdmissionCase.ResolutionReason.EXIT_CONFIRMED
        )
        resolved_case.save(
            update_fields=["resolution_reason", "updated_at"]
        )

        self._assert_blocked_without_reversal(operation)


# ---------------------------------------------------------------------------
# R4: the real batch rollback command
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestBatchRollbackCommand:
    def test_batch_rollback_restores_cases_and_merge(self) -> None:
        batch_uuid = uuid.uuid4()
        operation, case, before = _merge_pair_in_batch(
            batch_uuid, 1, "BATCH-1"
        )
        case.refresh_from_db()
        assert case.resolved_at is not None
        assert operation.relation_manifest["backfill"]["batch_uuid"] == str(
            batch_uuid
        )

        out = StringIO()
        call_command(
            "rollback_admission_reconciliation",
            batch=str(batch_uuid),
            stdout=out,
        )

        assert f"batch_uuid={batch_uuid}" in out.getvalue()
        assert "merge_operations=1" in out.getvalue()
        case.refresh_from_db()
        assert (case.resolved_at, case.resolution_reason, case.updated_at) == (
            before[0],
            before[1],
            before[2],
        )
        assert case.resolved_at is None
        operation.refresh_from_db()
        assert operation.rolled_back_at is not None

    def test_operation_rollback_restores_cases(self) -> None:
        _, open_row, closed_row = _pair()
        case = _open_case(open_row)
        operation = _merge(first=closed_row, second=open_row)

        out = StringIO()
        call_command(
            "rollback_admission_reconciliation",
            operation=str(operation.operation_uuid),
            stdout=out,
        )

        assert f"operation_uuid={operation.operation_uuid}" in out.getvalue()
        assert "kind=merge_operation" in out.getvalue()
        case.refresh_from_db()
        assert case.resolved_at is None
        operation.refresh_from_db()
        assert operation.rolled_back_at is not None

    def test_one_drifted_item_leaves_the_whole_batch_intact(self) -> None:
        batch_uuid = uuid.uuid4()
        first_operation, first_case, _ = _merge_pair_in_batch(
            batch_uuid, 1, "BATCH-A"
        )
        second_operation, second_case, _ = _merge_pair_in_batch(
            batch_uuid, 2, "BATCH-B"
        )
        # Drift on item 1 (reversed last): item 2 is reversed first inside the
        # batch transaction, so its restoration must be rolled back too.
        first_case.refresh_from_db()
        first_case.resolved_at = _dt("2026-06-01T00:00:00")
        first_case.save(update_fields=["resolved_at", "updated_at"])
        first_state = _structural_state(first_operation)
        second_state = _structural_state(second_operation)

        with pytest.raises(CommandError):
            _rollback_batch(batch_uuid)

        assert _structural_state(first_operation) == first_state
        assert _structural_state(second_operation) == second_state
        second_case.refresh_from_db()
        assert second_case.resolved_at is not None
        first_operation.refresh_from_db()
        second_operation.refresh_from_db()
        assert first_operation.rolled_back_at is None
        assert second_operation.rolled_back_at is None
