"""Integrated confirmed-pair remediation flow (RSDP-S3 verification).

Exercises the whole domain chain with synthetic clinical content and in both
pair orientations: the RSDP-S2 decision confirms one closed episode for the
pair, the pure bridge derives the merge authorization, the real merge runs
with the explicit opt-in, the audit records the case transitions, and the
existing rollback CLI restores cases, admissions and relations together.

No Playwright, no portal and no production data participate: the source
capture is the normalized in-memory evidence RSDP-S2 delivers.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command

from apps.clinical_docs.models import ClinicalEvent
from apps.ingestion.models import IngestionRun
from apps.patients.admission_merge import (
    STALE_CASE_TRANSITIONS_KEY,
    merge_admissions,
)
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    Patient,
    StaleAdmissionCase,
)
from apps.patients.reconciliation import backfill_batch_payload
from apps.patients.stale_pair_remediation import (
    CONFIRMATION_CONFIRMED,
    SourceAdmissionEpisode,
    SourceHistoryCapture,
    StalePairPeriod,
    decide_pair_confirmation,
    pair_merge_authorization,
)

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


def _make_patient() -> Patient:
    return Patient.objects.create(
        patient_source_key="P_FLOW_1",
        source_system="tasy",
        name="PACIENTE FLOW SINTETICO",
    )


def _make_admission(
    patient: Patient,
    key: str,
    end: str | None = None,
) -> Admission:
    return Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=key,
        admission_date=_dt("2026-05-01T08:00:00"),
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


def _confirmed_authorization(*, patient_record: str):
    """Run the S2 decision and its pure bridge over synthetic evidence."""
    period = StalePairPeriod(
        local_admission_date=datetime.fromisoformat("2026-05-01").date(),
        admission_start=_dt("2026-05-01T08:00:00"),
        discharge_end=_dt("2026-05-03T10:00:00"),
    )
    capture = SourceHistoryCapture(
        identity_confirmed=True,
        episodes=(
            SourceAdmissionEpisode(
                starts_at=_dt("2026-05-01T08:00:00"),
                ends_at=_dt("2026-05-03T10:00:00"),
            ),
        ),
        captured_at=_dt("2026-05-04T12:00:00"),
    )
    decision = decide_pair_confirmation(
        period=period,
        capture=capture,
        inspected_at=_dt("2026-05-04T11:59:00"),
        now=_dt("2026-05-04T12:01:00"),
    )
    assert decision == CONFIRMATION_CONFIRMED
    return capture, pair_merge_authorization(
        patient_record=patient_record,
        period=period,
        capture=capture,
        decision=decision,
    )


@pytest.mark.django_db
class TestConfirmedPairRemediationFlow:
    @pytest.mark.parametrize("open_row_first", [True, False])
    def test_confirmation_merge_audit_and_rollback(
        self, open_row_first: bool
    ) -> None:
        patient = _make_patient()
        if open_row_first:
            open_row = _make_admission(patient, "ADM_OPEN")
            closed_row = _make_admission(
                patient, "ADM_CLOSED", end="2026-05-03T10:00:00"
            )
        else:
            closed_row = _make_admission(
                patient, "ADM_CLOSED", end="2026-05-03T10:00:00"
            )
            open_row = _make_admission(patient, "ADM_OPEN")
        canonical = open_row if open_row_first else closed_row
        incorporated = closed_row if open_row_first else open_row

        open_case = _open_case(open_row)
        closed_case = _open_case(closed_row)
        case_before = {
            case.pk: (case.resolved_at, case.resolution_reason, case.updated_at)
            for case in (open_case, closed_case)
        }
        event = ClinicalEvent.objects.create(
            admission=incorporated,
            patient=patient,
            event_identity_key="EVT-FLOW-1",
            content_hash="hash-flow-1",
            happened_at=_dt("2026-05-02T08:00:00"),
            author_name="DR. FLUXO",
            profession_type="medica",
            content_text="Evolucao sintetica do fluxo integrado.",
        )

        capture, authorization = _confirmed_authorization(
            patient_record=patient.patient_source_key
        )
        assert authorization.confirmation.captured_at == capture.captured_at
        batch_uuid = uuid.uuid4()
        with backfill_batch_payload(
            {"batch_uuid": str(batch_uuid), "item_order": 1}
        ):
            result = merge_admissions(
                first=incorporated,
                second=canonical,
                confirmation=authorization.confirmation,
                expected_fingerprint=authorization.fingerprint,
                resolve_stale_cases=True,
            )
        operation = AdmissionMergeOperation.objects.get(
            operation_uuid=result.operation_uuid
        )

        # The merge keeps the oldest row and hides (never deletes) the other.
        assert operation.canonical_admission_id == canonical.pk
        assert operation.merged_admission_id == incorporated.pk
        assert operation.source_confirmed_at == capture.captured_at
        incorporated.refresh_from_db()
        assert incorporated.merged_into_id == canonical.pk
        assert Admission.all_objects.filter(
            pk__in=[canonical.pk, incorporated.pk]
        ).count() == 2

        # Queue completion: both open cases resolved in the merge transaction.
        for case in (open_case, closed_case):
            case.refresh_from_db()
            assert case.resolved_at is not None
            assert case.resolution_reason == "exit_confirmed"
        transitions = operation.relation_manifest["stale_cases"][
            STALE_CASE_TRANSITIONS_KEY
        ]
        assert {item["case_id"] for item in transitions["resolved"]} == {
            open_case.pk,
            closed_case.pk,
        }

        # Relation conservation inside the merge.
        event.refresh_from_db()
        assert event.admission_id == canonical.pk

        # The existing rollback command restores cases, admissions, relations
        # and the audit mark in one atomic batch.
        out = StringIO()
        call_command(
            "rollback_admission_reconciliation",
            batch=str(batch_uuid),
            stdout=out,
        )
        assert "merge_operations=1" in out.getvalue()
        for case in (open_case, closed_case):
            case.refresh_from_db()
            assert (
                case.resolved_at,
                case.resolution_reason,
                case.updated_at,
            ) == case_before[case.pk]
        event.refresh_from_db()
        assert event.admission_id == incorporated.pk
        incorporated.refresh_from_db()
        canonical.refresh_from_db()
        assert incorporated.merged_into_id is None
        expected_canonical_discharge = (
            None if open_row_first else _dt("2026-05-03T10:00:00")
        )
        assert canonical.discharge_date == expected_canonical_discharge
        operation.refresh_from_db()
        assert operation.rolled_back_at is not None
        # The scan/evaluation never needed a follow-up: both cases completed
        # inside the merge and reopened only through the explicit rollback.
        assert (
            StaleAdmissionCase.objects.filter(resolved_at__isnull=True).count()
            == 2
        )
