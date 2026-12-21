"""Unit tests for PatientSourceAlias, lookups, hardened merge, and admin/CLI."""

from __future__ import annotations

import json
from datetime import date, datetime
from io import StringIO
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from django.contrib import admin as django_admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.utils import timezone

from apps.census.models import CensusSnapshot, PatientMovement
from apps.clinical_docs.models import ClinicalEvent
from apps.discharges.services import process_discharges
from apps.ingestion.models import IngestionRun
from apps.ingestion.services import _upsert_patient
from apps.patients.admin import PatientAdmin
from apps.patients.models import (
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    Patient,
    PatientIdentifierHistory,
    PatientMergeOperation,
    PatientRecordChangeCase,
    PatientSourceAlias,
)
from apps.patients.patient_merge import (
    UnhandledPatientRelation,
    build_relation_registry,
    execute_patient_merge,
)
from apps.patients.reconciliation import (
    DischargeExitEvidence,
    decide_discharge_match,
)
from apps.patients.services import (
    merge_patients,
    resolve_patient_by_source_key,
    search_patients,
)

TZ_LOCAL = ZoneInfo("America/Bahia")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


@pytest.mark.django_db
class TestPatientAliasAndSchema:
    def test_patient_source_alias_unique_per_source_system(self) -> None:
        p1 = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW1", name="PACIENTE UM"
        )
        p2 = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW2", name="PACIENTE DOIS"
        )
        PatientSourceAlias.objects.create(
            patient=p1, source_system="tasy", alias_key="OLD1"
        )
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                PatientSourceAlias.objects.create(
                    patient=p2, source_system="tasy", alias_key="OLD1"
                )

        p_other = Patient.objects.create(
            source_system="aghu", patient_source_key="NEW3", name="PACIENTE TRES"
        )
        alias_other = PatientSourceAlias.objects.create(
            patient=p_other, source_system="aghu", alias_key="OLD1"
        )
        assert alias_other.pk is not None

    def test_record_change_case_partial_unique_open_only(self) -> None:
        case1 = PatientRecordChangeCase.objects.create(
            source_system="tasy",
            old_source_key="OLD10",
            new_source_key="NEW10",
            status="pending_confirmation",
        )
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                PatientRecordChangeCase.objects.create(
                    source_system="tasy",
                    old_source_key="OLD10",
                    new_source_key="NEW10",
                    status="pending_confirmation",
                )

        case1.status = "dismissed"
        case1.resolved_at = timezone.now()
        case1.save()

        case2 = PatientRecordChangeCase.objects.create(
            source_system="tasy",
            old_source_key="OLD10",
            new_source_key="NEW10",
            status="pending_confirmation",
        )
        assert case2.pk != case1.pk


@pytest.mark.django_db
class TestAliasAwareResolution:
    def test_resolve_patient_by_source_key_precedence_and_empty(self) -> None:
        assert resolve_patient_by_source_key("") is None
        assert resolve_patient_by_source_key("   ") is None

        canonical = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW456", name="MARIA"
        )
        PatientSourceAlias.objects.create(
            patient=canonical, source_system="tasy", alias_key="OLD123"
        )

        assert resolve_patient_by_source_key("NEW456") == canonical
        assert resolve_patient_by_source_key(" OLD123 ") == canonical
        assert resolve_patient_by_source_key("OLD123", source_system="aghu") is None

        # Current key must win even if an alias with the same key points elsewhere.
        other = Patient.objects.create(
            source_system="tasy", patient_source_key="OTHER", name="JOSE"
        )
        PatientSourceAlias.objects.create(
            patient=other, source_system="tasy", alias_key="DIRECT_KEY"
        )
        direct = Patient.objects.create(
            source_system="tasy", patient_source_key="DIRECT_KEY", name="ANA"
        )
        assert resolve_patient_by_source_key("DIRECT_KEY") == direct

    def test_decide_discharge_match_resolves_via_alias(self) -> None:
        canonical = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW456", name="MARIA"
        )
        PatientSourceAlias.objects.create(
            patient=canonical, source_system="tasy", alias_key="OLD123"
        )
        admission = Admission.objects.create(
            patient=canonical,
            source_system="tasy",
            source_admission_key="ADM-1",
            admission_date=_dt("2026-12-10T08:00:00"),
        )
        evidence = DischargeExitEvidence(
            patient_record="OLD123",
            exit_datetime=_dt("2026-12-20T14:30:00"),
            admission_local_date=date(2026, 12, 10),
            source_system="tasy",
        )
        decision = decide_discharge_match(evidence=evidence)
        assert decision.status == RECONCILIATION_STATUS_RECONCILED
        assert decision.admission == admission

    def test_process_discharges_resolves_via_alias_without_synthetic_patient(self) -> None:
        canonical = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW456", name="MARIA"
        )
        PatientSourceAlias.objects.create(
            patient=canonical, source_system="tasy", alias_key="OLD123"
        )
        admission = Admission.objects.create(
            patient=canonical,
            source_system="tasy",
            source_admission_key="ADM-1",
            admission_date=_dt("2026-12-10T08:00:00"),
        )

        metrics = process_discharges(
            [
                {
                    "prontuario": "OLD123",
                    "nome": "MARIA",
                    "data_internacao": "10/12/2026",
                }
            ],
            discharge_date=_dt("2026-12-20T14:30:00"),
        )

        assert metrics["recovered_patients_created"] == 0
        assert metrics["discharge_set"] == 1
        assert Patient.objects.count() == 1
        admission.refresh_from_db()
        assert admission.discharge_date == _dt("2026-12-20T14:30:00")

    def test_search_patients_includes_aliases_without_duplicates(self) -> None:
        canonical = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW456", name="MARIA"
        )
        PatientSourceAlias.objects.create(
            patient=canonical, source_system="tasy", alias_key="OLD123"
        )
        PatientSourceAlias.objects.create(
            patient=canonical, source_system="tasy", alias_key="OLD1239"
        )

        results = list(search_patients("OLD123"))
        assert results == [canonical]

    def test_upsert_patient_resolves_via_alias(self) -> None:
        canonical = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW456", name="MARIA"
        )
        PatientSourceAlias.objects.create(
            patient=canonical, source_system="tasy", alias_key="OLD123"
        )
        run = IngestionRun.objects.create(status="running")

        resolved = _upsert_patient(
            {
                "patient_source_key": "OLD123",
                "source_system": "tasy",
                "patient_name": "MARIA",
            },
            run,
        )
        assert resolved.pk == canonical.pk
        assert Patient.objects.count() == 1


@pytest.mark.django_db
class TestHardenedPatientMergeUnit:
    def test_registry_covers_all_relations_and_rejects_unknown(self, monkeypatch) -> None:
        registry = build_relation_registry()
        expected_accessors = {
            "admissions",
            "events",
            "movements",
            "id_history",
            "source_aliases",
            "record_change_cases_as_old",
            "record_change_cases_as_new",
        }
        assert expected_accessors <= set(registry)

        keep = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW1", name="KEEP"
        )
        merge = Patient.objects.create(
            source_system="tasy", patient_source_key="OLD1", name="MERGE"
        )

        fake_rel = SimpleNamespace(
            get_accessor_name=lambda: "unexpected_clinical_fk",
            many_to_many=False,
            field=SimpleNamespace(name="patient", concrete=True),
            one_to_one=False,
        )
        monkeypatch.setattr(
            Patient._meta,
            "related_objects",
            (*Patient._meta.related_objects, fake_rel),
        )

        with pytest.raises(UnhandledPatientRelation):
            merge_patients(keep=keep, merge=merge)

        assert Patient.objects.filter(pk=merge.pk).exists()

    def test_merge_preserves_movements_history_alias_gaps_and_zero_phi_audit(self) -> None:
        keep = Patient.objects.create(
            source_system="tasy",
            patient_source_key="NEW_KEY_999",
            name="MARIA SILVA",
            mother_name="ANA REAL",
            cpf="",
        )
        merge = Patient.objects.create(
            source_system="tasy",
            patient_source_key="OLD_KEY_111",
            name="MARIA SILVA",
            mother_name="ANA DIFERENTE",
            cpf="12345678901",
            date_of_birth=date(1985, 3, 15),
        )
        adm_old = Admission.objects.create(
            patient=merge,
            source_system="tasy",
            source_admission_key="ADM-OLD",
            admission_date=_dt("2026-12-10T08:00:00"),
        )
        ClinicalEvent.objects.create(
            admission=adm_old,
            patient=merge,
            event_identity_key="evt-a",
            content_hash="hash-a",
            happened_at=_dt("2026-12-11T10:00:00"),
            author_name="DR TESTE",
            profession_type="medica",
            content_text="CONFIDENTIAL CLINICAL TEXT",
        )
        PatientIdentifierHistory.objects.create(
            patient=merge,
            identifier_type="cns",
            old_value="000",
            new_value="111",
        )
        mv_keep = PatientMovement.objects.create(
            patient=keep,
            movement_date=date(2026, 12, 10),
            sector="UTI",
            bed="01",
            first_seen_at=_dt("2026-12-10T09:00:00"),
            last_seen_at=_dt("2026-12-10T10:00:00"),
            source_movement_at=None,
        )
        PatientMovement.objects.create(
            patient=merge,
            admission=adm_old,
            movement_date=date(2026, 12, 10),
            sector="UTI",
            bed="01",
            first_seen_at=_dt("2026-12-10T09:00:00"),
            last_seen_at=_dt("2026-12-10T10:00:00"),
            source_movement_at=_dt("2026-12-10T08:30:00"),
        )
        mv_merge_unique = PatientMovement.objects.create(
            patient=merge,
            admission=adm_old,
            movement_date=date(2026, 12, 12),
            sector="ENFERMARIA",
            bed="05",
            first_seen_at=_dt("2026-12-12T09:00:00"),
            last_seen_at=_dt("2026-12-12T10:00:00"),
        )
        queued_dead = IngestionRun.objects.create(
            status="queued",
            intent="admissions_only",
            parameters_json={"patient_record": "OLD_KEY_111"},
        )
        queued_live = IngestionRun.objects.create(
            status="queued",
            intent="admissions_only",
            parameters_json={"patient_record": "NEW_KEY_999"},
        )

        result = execute_patient_merge(
            keep=keep, merge=merge, trigger_kind="manual_cli"
        )

        keep.refresh_from_db()
        assert keep.cpf == "12345678901"
        assert keep.date_of_birth == date(1985, 3, 15)
        assert keep.mother_name == "ANA REAL"

        assert PatientMovement.objects.filter(patient=keep).count() == 2
        mv_keep.refresh_from_db()
        assert mv_keep.source_movement_at == _dt("2026-12-10T08:30:00")
        assert mv_keep.sequence == 0
        mv_merge_unique.refresh_from_db()
        assert mv_merge_unique.patient_id == keep.pk
        assert mv_merge_unique.sequence == 1

        assert PatientIdentifierHistory.objects.filter(patient=keep).count() == 2
        assert resolve_patient_by_source_key("OLD_KEY_111") == keep

        queued_dead.refresh_from_db()
        assert queued_dead.status == "failed"
        assert queued_dead.failure_reason == "superseded_patient_key"
        assert queued_dead.next_retry_at is None
        queued_live.refresh_from_db()
        assert queued_live.status == "queued"

        op = PatientMergeOperation.objects.get(operation_uuid=result.operation_uuid)
        payload = json.dumps(
            {
                "before_state": op.before_state,
                "relation_manifest": op.relation_manifest,
            }
        )
        for forbidden in (
            "MARIA SILVA",
            "ANA REAL",
            "ANA DIFERENTE",
            "12345678901",
            "OLD_KEY_111",
            "NEW_KEY_999",
            "CONFIDENTIAL CLINICAL TEXT",
        ):
            assert forbidden not in payload


@pytest.mark.django_db
class TestPatientAdminAndCli:
    def _admin_request(self):
        request = RequestFactory().post("/")
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_admin_does_not_blindly_keep_lowest_pk(self) -> None:
        # Old key has lower PK; live key has higher PK + active census + newer admission.
        old_patient = Patient.objects.create(
            source_system="tasy", patient_source_key="OLD100", name="PACIENTE X"
        )
        new_patient = Patient.objects.create(
            source_system="tasy", patient_source_key="NEW200", name="PACIENTE X"
        )
        Admission.objects.create(
            patient=old_patient,
            source_system="tasy",
            source_admission_key="ADM-OLD",
            admission_date=_dt("2026-12-10T08:00:00"),
            discharge_date=_dt("2026-12-12T10:00:00"),
        )
        Admission.objects.create(
            patient=new_patient,
            source_system="tasy",
            source_admission_key="ADM-NEW",
            admission_date=_dt("2026-12-20T08:00:00"),
            discharge_date=None,
        )
        CensusSnapshot.objects.create(
            captured_at=_dt("2026-12-21T09:00:00"),
            setor="UTI",
            leito="01",
            prontuario="NEW200",
            nome="PACIENTE X",
            bed_status="occupied",
        )

        model_admin = PatientAdmin(Patient, django_admin.site)
        request = self._admin_request()
        model_admin.merge_selected_patients(
            request,
            Patient.objects.filter(pk__in=[old_patient.pk, new_patient.pk]),
        )

        assert Patient.objects.filter(pk=new_patient.pk).exists()
        assert not Patient.objects.filter(pk=old_patient.pk).exists()
        assert resolve_patient_by_source_key("OLD100") == new_patient

    def test_admin_refuses_ambiguous_tie_without_signals(self) -> None:
        p1 = Patient.objects.create(
            source_system="tasy", patient_source_key="TIE1", name="EMPATE"
        )
        p2 = Patient.objects.create(
            source_system="tasy", patient_source_key="TIE2", name="EMPATE"
        )
        model_admin = PatientAdmin(Patient, django_admin.site)
        request = self._admin_request()
        model_admin.merge_selected_patients(
            request,
            Patient.objects.filter(pk__in=[p1.pk, p2.pk]),
        )
        assert Patient.objects.filter(pk=p1.pk).exists()
        assert Patient.objects.filter(pk=p2.pk).exists()

    def test_cli_dry_run_is_default_and_validates_flags(self) -> None:
        old_p = Patient.objects.create(
            source_system="tasy", patient_source_key="CLI_OLD", name="PACIENTE CLI"
        )
        new_p = Patient.objects.create(
            source_system="tasy", patient_source_key="CLI_NEW", name="PACIENTE CLI"
        )
        out = StringIO()
        call_command(
            "consolidate_patient_record_change",
            "--old-key",
            "CLI_OLD",
            "--new-key",
            "CLI_NEW",
            stdout=out,
        )
        assert "dry-run" in out.getvalue().lower()
        assert Patient.objects.filter(pk=old_p.pk).exists()
        assert Patient.objects.filter(pk=new_p.pk).exists()

        with pytest.raises(CommandError):
            call_command(
                "consolidate_patient_record_change",
                "--old-key",
                "CLI_OLD",
                "--new-key",
                "CLI_NEW",
                "--dry-run",
                "--apply",
            )
