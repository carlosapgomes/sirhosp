"""Integration tests for record-change merge, admission pairing, and rollback."""

from __future__ import annotations

from datetime import date, datetime
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command

from apps.census.models import PatientMovement
from apps.clinical_docs.models import ClinicalEvent
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    Patient,
    PatientIdentifierHistory,
    PatientMergeOperation,
    PatientRecordChangeCase,
    PatientSourceAlias,
)
from apps.patients.patient_merge import (
    PatientMergeRollbackBlocked,
    execute_patient_merge,
    rollback_patient_merge,
)
from apps.patients.services import resolve_patient_by_source_key

TZ_LOCAL = ZoneInfo("America/Bahia")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


def _setup_record_change_pair():
    old_patient = Patient.objects.create(
        source_system="tasy",
        patient_source_key="OLD123",
        name="JOSE CARLOS",
        cpf="98765432100",
        date_of_birth=date(1970, 5, 20),
    )
    new_patient = Patient.objects.create(
        source_system="tasy",
        patient_source_key="NEW456",
        name="JOSE CARLOS",
        mother_name="MARIA JOSE",
    )
    older_adm = Admission.objects.create(
        patient=old_patient,
        source_system="tasy",
        source_admission_key="ADM-OLD-1",
        admission_date=_dt("2026-12-10T08:00:00"),
        ward="UTI",
        bed="02",
    )
    newer_adm = Admission.objects.create(
        patient=new_patient,
        source_system="tasy",
        source_admission_key="ADM-NEW-2",
        admission_date=_dt("2026-12-10T08:00:00"),
        ward="",
        bed="",
    )
    ev1 = ClinicalEvent.objects.create(
        admission=older_adm,
        patient=old_patient,
        event_identity_key="ev-int-1",
        content_hash="h1",
        happened_at=_dt("2026-12-11T09:00:00"),
        author_name="DR A",
        profession_type="medica",
        content_text="Evolucao 1",
    )
    ev2 = ClinicalEvent.objects.create(
        admission=older_adm,
        patient=old_patient,
        event_identity_key="ev-int-2",
        content_hash="h2",
        happened_at=_dt("2026-12-12T09:00:00"),
        author_name="DR B",
        profession_type="medica",
        content_text="Evolucao 2",
    )
    mv_keep_overlap = PatientMovement.objects.create(
        patient=new_patient,
        admission=newer_adm,
        movement_date=date(2026, 12, 10),
        sector="UTI",
        bed="02",
        first_seen_at=_dt("2026-12-10T08:30:00"),
        last_seen_at=_dt("2026-12-10T09:00:00"),
        source_movement_at=None,
    )
    mv_old_overlap = PatientMovement.objects.create(
        patient=old_patient,
        admission=older_adm,
        movement_date=date(2026, 12, 10),
        sector="UTI",
        bed="02",
        first_seen_at=_dt("2026-12-10T08:30:00"),
        last_seen_at=_dt("2026-12-10T09:00:00"),
        source_movement_at=_dt("2026-12-10T08:05:00"),
    )
    mv_old_unique = PatientMovement.objects.create(
        patient=old_patient,
        admission=older_adm,
        movement_date=date(2026, 12, 15),
        sector="ENFERMARIA",
        bed="10",
        first_seen_at=_dt("2026-12-15T08:30:00"),
        last_seen_at=_dt("2026-12-15T09:00:00"),
    )
    hist = PatientIdentifierHistory.objects.create(
        patient=old_patient,
        identifier_type="cns",
        old_value="1",
        new_value="2",
    )
    prior_alias = PatientSourceAlias.objects.create(
        patient=old_patient,
        source_system="tasy",
        alias_key="OLDER000",
    )
    case = PatientRecordChangeCase.objects.create(
        source_system="tasy",
        old_patient=old_patient,
        new_patient=new_patient,
        old_source_key="OLD123",
        new_source_key="NEW456",
        status="pending_confirmation",
    )
    queued_run = IngestionRun.objects.create(
        status="queued",
        intent="admissions_only",
        parameters_json={"patient_record": "OLD123"},
    )
    return {
        "old_patient": old_patient,
        "new_patient": new_patient,
        "older_adm": older_adm,
        "newer_adm": newer_adm,
        "ev1": ev1,
        "ev2": ev2,
        "mv_keep_overlap": mv_keep_overlap,
        "mv_old_overlap": mv_old_overlap,
        "mv_old_unique": mv_old_unique,
        "hist": hist,
        "prior_alias": prior_alias,
        "case": case,
        "queued_run": queued_run,
    }


@pytest.mark.django_db
class TestPatientMergeAndRollbackIntegration:
    def test_full_merge_and_structural_rollback(self) -> None:
        fx = _setup_record_change_pair()
        old_patient = fx["old_patient"]
        old_pk = old_patient.pk
        new_patient = fx["new_patient"]
        older_adm = fx["older_adm"]
        newer_adm = fx["newer_adm"]
        old_overlap_pk = fx["mv_old_overlap"].pk

        result = execute_patient_merge(
            keep=new_patient,
            merge=old_patient,
            trigger_kind="manual_cli",
        )

        assert not Patient.objects.filter(pk=old_pk).exists()
        new_patient.refresh_from_db()
        assert new_patient.cpf == "98765432100"
        assert new_patient.date_of_birth == date(1970, 5, 20)
        assert new_patient.mother_name == "MARIA JOSE"

        # Older admission kept canonical; newer same-date admission merged into older.
        older_adm.refresh_from_db()
        newer_adm.refresh_from_db()
        assert older_adm.patient_id == new_patient.pk
        assert older_adm.merged_into_id is None
        assert newer_adm.patient_id == new_patient.pk
        assert newer_adm.merged_into_id == older_adm.pk
        assert result.admission_merge_operation_uuid is not None
        assert AdmissionMergeOperation.objects.filter(
            operation_uuid=result.admission_merge_operation_uuid
        ).exists()

        # Clinical events, movements, history, and aliases preserved.
        assert ClinicalEvent.objects.filter(
            patient=new_patient, admission=older_adm
        ).count() == 2
        assert PatientMovement.objects.filter(patient=new_patient).count() == 2
        fx["mv_keep_overlap"].refresh_from_db()
        assert fx["mv_keep_overlap"].source_movement_at == _dt("2026-12-10T08:05:00")
        assert resolve_patient_by_source_key("OLD123") == new_patient
        assert resolve_patient_by_source_key("OLDER000") == new_patient

        fx["queued_run"].refresh_from_db()
        assert fx["queued_run"].status == "failed"
        assert fx["queued_run"].failure_reason == "superseded_patient_key"

        # Rollback reverses everything atomically.
        rollback_result = rollback_patient_merge(result.operation_uuid)
        assert rollback_result.restored_patient_id == old_pk

        restored = Patient.objects.get(pk=old_pk)
        assert restored.patient_source_key == "OLD123"
        assert restored.cpf == "98765432100"
        assert restored.date_of_birth == date(1970, 5, 20)

        new_patient.refresh_from_db()
        assert new_patient.cpf == ""
        assert new_patient.date_of_birth is None
        assert new_patient.mother_name == "MARIA JOSE"

        older_adm.refresh_from_db()
        newer_adm.refresh_from_db()
        assert older_adm.patient_id == old_pk
        assert newer_adm.patient_id == new_patient.pk
        assert newer_adm.merged_into_id is None

        adm_op = AdmissionMergeOperation.objects.get(
            operation_uuid=result.admission_merge_operation_uuid
        )
        assert adm_op.rolled_back_at is not None

        assert ClinicalEvent.objects.filter(patient=restored).count() == 2
        assert PatientMovement.objects.filter(patient=restored).count() == 2
        assert PatientMovement.objects.filter(pk=old_overlap_pk, patient=restored).exists()
        fx["mv_keep_overlap"].refresh_from_db()
        assert fx["mv_keep_overlap"].source_movement_at is None
        assert resolve_patient_by_source_key("OLD123") == restored
        assert resolve_patient_by_source_key("OLDER000") == restored

        fx["case"].refresh_from_db()
        assert fx["case"].old_patient_id == old_pk

        op = PatientMergeOperation.objects.get(operation_uuid=result.operation_uuid)
        assert op.rolled_back_at is not None

        # Second rollback refuses.
        with pytest.raises(PatientMergeRollbackBlocked):
            rollback_patient_merge(result.operation_uuid)

    def test_rollback_refuses_atomically_on_drift(self) -> None:
        fx = _setup_record_change_pair()
        old_pk = fx["old_patient"].pk
        new_patient = fx["new_patient"]

        result = execute_patient_merge(
            keep=new_patient,
            merge=fx["old_patient"],
            trigger_kind="manual_cli",
        )

        # Mutate keep patient's demographics after merge -> drift.
        new_patient.refresh_from_db()
        new_patient.mother_name = "MUTATED AFTER MERGE"
        new_patient.save()

        with pytest.raises(PatientMergeRollbackBlocked):
            rollback_patient_merge(result.operation_uuid)

        assert not Patient.objects.filter(pk=old_pk).exists()
        op = PatientMergeOperation.objects.get(operation_uuid=result.operation_uuid)
        assert op.rolled_back_at is None

    def test_rollback_refuses_on_movement_drift(self) -> None:
        fx = _setup_record_change_pair()
        old_pk = fx["old_patient"].pk
        new_patient = fx["new_patient"]

        result = execute_patient_merge(
            keep=new_patient,
            merge=fx["old_patient"],
            trigger_kind="manual_cli",
        )

        # Add a new post-merge movement -> sequence/set drift.
        PatientMovement.objects.create(
            patient=new_patient,
            movement_date=date(2026, 12, 21),
            sector="POST_MERGE",
            bed="99",
            sequence=99,
            first_seen_at=_dt("2026-12-21T10:00:00"),
            last_seen_at=_dt("2026-12-21T10:00:00"),
        )

        with pytest.raises(PatientMergeRollbackBlocked):
            rollback_patient_merge(result.operation_uuid)

        assert not Patient.objects.filter(pk=old_pk).exists()

    def test_cli_apply_and_rollback(self) -> None:
        fx = _setup_record_change_pair()
        old_pk = fx["old_patient"].pk
        new_pk = fx["new_patient"].pk

        apply_out = StringIO()
        call_command(
            "consolidate_patient_record_change",
            "--old-key",
            "OLD123",
            "--new-key",
            "NEW456",
            "--apply",
            stdout=apply_out,
        )
        assert not Patient.objects.filter(pk=old_pk).exists()
        op = PatientMergeOperation.objects.get(
            keep_patient_id=new_pk, merged_patient_id=old_pk
        )
        assert str(op.operation_uuid) in apply_out.getvalue()

        rb_out = StringIO()
        call_command(
            "consolidate_patient_record_change",
            "--rollback",
            str(op.operation_uuid),
            stdout=rb_out,
        )
        assert Patient.objects.filter(pk=old_pk).exists()
        op.refresh_from_db()
        assert op.rolled_back_at is not None
