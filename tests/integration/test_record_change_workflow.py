"""Integration tests for two-stage record-change continuity workflow."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from io import StringIO
from threading import Barrier, Thread
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.db import close_old_connections
from django.utils import timezone

from apps.census.models import BedStatus, CensusSnapshot, PatientMovement
from apps.census.services import process_census_snapshot
from apps.clinical_docs.models import ClinicalEvent
from apps.ingestion.models import CensusExecutionBatch, IngestionRun
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    Patient,
    PatientMergeOperation,
    PatientRecordChangeCase,
    PatientSourceAlias,
)
from apps.patients.record_change import evaluate_pending_record_change_for_key

TZ_LOCAL = ZoneInfo("America/Bahia")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


def _add_filler_snapshots(
    *,
    captured_at: datetime,
    run: IngestionRun,
    exclude: set[str],
    sector_count: int = 40,
) -> None:
    missing = max(0, sector_count - len(exclude))
    CensusSnapshot.objects.bulk_create(
        [
            CensusSnapshot(
                captured_at=captured_at,
                ingestion_run=run,
                setor=f"SETOR INT {i:03d}",
                leito=f"I{i:03d}",
                prontuario="",
                nome="DESOCUPADO",
                especialidade="",
                bed_status=BedStatus.EMPTY,
            )
            for i in range(missing)
        ]
    )


def _create_census_case(
    *,
    old_key: str = "OLD-WF-1",
    new_key: str = "NEW-WF-2",
    old_name: str = "JOAO DA SILVA",
    new_name: str = "JOAO DA SILVA",
    old_adm_dt: datetime | None = None,
    ward: str = "UTI A",
    bed: str = "U01",
    old_cpf: str = "",
    old_cns: str = "",
    old_dob: date | None = None,
    old_mother: str = "",
) -> tuple[Patient, Admission, PatientRecordChangeCase]:
    adm_dt = old_adm_dt or _dt("2026-12-10T08:15:00")
    old_patient = Patient.objects.create(
        source_system="tasy",
        patient_source_key=old_key,
        name=old_name,
        cpf=old_cpf,
        cns=old_cns,
        date_of_birth=old_dob,
        mother_name=old_mother,
    )
    old_adm = Admission.objects.create(
        patient=old_patient,
        source_system="tasy",
        source_admission_key=f"ADM-{old_key}",
        admission_date=adm_dt,
        ward=ward,
        bed=bed,
    )
    ClinicalEvent.objects.create(
        admission=old_adm,
        patient=old_patient,
        event_identity_key=f"ev-{old_key}",
        content_hash="hash-1",
        happened_at=adm_dt + timedelta(hours=2),
        author_name="DR TESTE",
        profession_type="medica",
        content_text="Evolucao sintetica",
    )
    PatientMovement.objects.create(
        patient=old_patient,
        admission=old_adm,
        movement_date=adm_dt.date(),
        sector=ward,
        bed=bed,
        first_seen_at=adm_dt,
        last_seen_at=adm_dt + timedelta(hours=1),
    )

    t1 = _dt("2026-12-11T08:00:00")
    run1 = IngestionRun.objects.create(status="succeeded", intent="census_extraction")
    CensusSnapshot.objects.create(
        captured_at=t1,
        ingestion_run=run1,
        setor=ward,
        leito=bed,
        prontuario=old_key,
        nome=old_name,
        data_internacao=adm_dt.strftime("%d/%m/%Y"),
        bed_status=BedStatus.OCCUPIED,
    )
    _add_filler_snapshots(captured_at=t1, run=run1, exclude={ward})

    t2 = _dt("2026-12-11T09:00:00")
    run2 = IngestionRun.objects.create(status="succeeded", intent="census_extraction")
    CensusSnapshot.objects.create(
        captured_at=t2,
        ingestion_run=run2,
        setor=ward,
        leito=bed,
        prontuario=new_key,
        nome=new_name,
        data_internacao=adm_dt.strftime("%d/%m/%Y"),
        bed_status=BedStatus.OCCUPIED,
    )
    _add_filler_snapshots(captured_at=t2, run=run2, exclude={ward})

    process_census_snapshot(run_id=run2.pk)
    case = PatientRecordChangeCase.objects.get(
        old_source_key=old_key, new_source_key=new_key
    )
    return old_patient, old_adm, case


def _run_persistent_worker_for_key(
    monkeypatch,
    *,
    admissions_payload: list[dict],
    demographics_payload: dict,
) -> None:
    adapter = MagicMock()
    adapter.ensure_session_ready.return_value = True
    adapter.get_admission_snapshot.return_value = admissions_payload
    adapter.get_demographics.return_value = demographics_payload
    adapter.controller.restart_required.return_value = False
    monkeypatch.setattr(
        "apps.ingestion.management.commands.process_ingestion_runs_persistent_session.Command._create_adapter",
        lambda self: adapter,
    )
    call_command(
        "process_ingestion_runs_persistent_session",
        stdout=StringIO(),
        stderr=StringIO(),
    )


@pytest.mark.django_db
class TestTwoStageRecordChangeWorkflow:
    def test_waits_for_both_intents_at_or_after_case_created_at(
        self, monkeypatch
    ) -> None:
        old_patient, old_adm, case = _create_census_case(
            old_cpf="12345678900",
        )
        # Pre-case succeeded demographics_only must NOT satisfy Stage 2.
        pre_demo = IngestionRun.objects.create(
            status="succeeded",
            intent="demographics_only",
            parameters_json={"patient_record": "NEW-WF-2", "intent": "demographics_only"},
        )
        IngestionRun.objects.filter(pk=pre_demo.pk).update(
            finished_at=case.created_at - timedelta(minutes=5)
        )

        # Remove queued demographics_only temporarily so only admissions_only runs now.
        demo_queued = IngestionRun.objects.get(
            status="queued",
            intent="demographics_only",
            parameters_json__patient_record="NEW-WF-2",
        )
        demo_queued.status = "failed"
        demo_queued.save(update_fields=["status"])

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": "ADM-NEW-WF-2",
                    "admission_start": "2026-12-10T08:15:00",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={},
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.PENDING_CONFIRMATION
        assert Patient.objects.filter(pk=old_patient.pk).exists()

        # Re-queue demographics_only; once it succeeds, Stage 2 auto-merges.
        demo_queued.status = "queued"
        demo_queued.save(update_fields=["status"])

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[],
            demographics_payload={
                "prontuario": "NEW-WF-2",
                "nome": "JOAO DA SILVA",
                "cpf": "123.456.789-00",
            },
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.AUTO_MERGED
        assert case.evidence_tier == PatientRecordChangeCase.EvidenceTier.GOLD
        assert case.resolved_at is not None
        assert not Patient.objects.filter(pk=old_patient.pk).exists()
        assert Admission.objects.filter(pk=old_adm.pk).exists()

    @pytest.mark.parametrize(
        "gold_kind,old_kwargs,demo_kwargs,patient_name",
        [
            (
                "cpf",
                {"old_cpf": "98765432100"},
                {"cpf": "987.654.321-00"},
                "MARIA CLARA",
            ),
            (
                "cns",
                {"old_cns": "700001234567890"},
                {"cns": "700001234567890"},
                "MARIA CLARA",
            ),
            (
                "dob_mother_even_provisional",
                {
                    "old_dob": date(2026, 12, 10),
                    "old_mother": "ANA MARIA JOSÉ",
                },
                {
                    "data_nascimento": "10/12/2026",
                    "nome_mae": "  Ana  Maria Jose ",
                },
                "RN DE ANA MARIA JOSE",
            ),
        ],
    )
    def test_gold_auto_consolidates_patient_and_admissions(
        self,
        monkeypatch,
        gold_kind: str,
        old_kwargs: dict,
        demo_kwargs: dict,
        patient_name: str,
    ) -> None:
        old_patient, old_adm, case = _create_census_case(
            old_key=f"OLD-G-{gold_kind}",
            new_key=f"NEW-G-{gold_kind}",
            old_name=patient_name,
            new_name=patient_name,
            **old_kwargs,
        )

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": f"ADM-NEW-{gold_kind}",
                    "admission_start": "2026-12-10T08:15:00",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={
                "prontuario": f"NEW-G-{gold_kind}",
                "nome": patient_name,
                **demo_kwargs,
            },
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.AUTO_MERGED
        assert case.evidence_tier == PatientRecordChangeCase.EvidenceTier.GOLD
        assert case.merge_operation is not None
        assert case.merge_operation.trigger_kind == PatientMergeOperation.TriggerKind.AUTO_GOLD

        new_patient = Patient.objects.get(patient_source_key=f"NEW-G-{gold_kind}")
        assert not Patient.objects.filter(pk=old_patient.pk).exists()
        assert Admission.objects.filter(patient=new_patient, pk=old_adm.pk).exists()
        assert AdmissionMergeOperation.objects.filter(
            canonical_admission_id=old_adm.pk
        ).exists()
        assert PatientSourceAlias.objects.filter(
            patient=new_patient, alias_key=f"OLD-G-{gold_kind}"
        ).exists()
        assert ClinicalEvent.objects.filter(patient=new_patient).count() == 1
        assert PatientMovement.objects.filter(patient=new_patient).count() == 1

    def test_silver_auto_consolidates_exact_timestamp_same_bed_non_provisional(
        self, monkeypatch
    ) -> None:
        old_patient, old_adm, case = _create_census_case(
            old_key="OLD-SILVER",
            new_key="NEW-SILVER",
            old_name="ROBERTO CARLOS SOUZA",
            new_name="ROBERTO CARLOS SOUZA",
            old_adm_dt=_dt("2026-12-10T08:15:00"),
            ward="UTI A",
            bed="U01",
        )

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": "ADM-NEW-SILVER",
                    "admission_start": "2026-12-10T08:15:00",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={
                "prontuario": "NEW-SILVER",
                "nome": "ROBERTO CARLOS SOUZA",
            },
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.AUTO_MERGED
        assert case.evidence_tier == PatientRecordChangeCase.EvidenceTier.SILVER
        assert case.merge_operation is not None
        assert (
            case.merge_operation.trigger_kind
            == PatientMergeOperation.TriggerKind.AUTO_SILVER
        )
        assert not Patient.objects.filter(pk=old_patient.pk).exists()

    @pytest.mark.parametrize(
        "provisional_name",
        [
            "RN DE MARIA SILVA",
            "RN MARIA SILVA",
            "RECEM NASCIDO DE MARIA",
            "RECÉM-NASCIDO DE MARIA",
            "FILHO DE MARIA",
            "GEMELAR I DE MARIA",
        ],
    )
    def test_provisional_newborn_names_require_manual_review_without_gold(
        self, monkeypatch, provisional_name: str
    ) -> None:
        old_patient, _, case = _create_census_case(
            old_key="OLD-RN",
            new_key="NEW-RN",
            old_name=provisional_name,
            new_name=provisional_name,
            old_adm_dt=_dt("2026-12-10T08:15:00"),
        )

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": "ADM-NEW-RN",
                    "admission_start": "2026-12-10T08:15:00",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={
                "prontuario": "NEW-RN",
                "nome": provisional_name,
            },
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.MANUAL_REVIEW_REQUIRED
        assert case.merge_operation is None
        assert Patient.objects.filter(pk=old_patient.pk).exists()
        assert Patient.objects.filter(patient_source_key="NEW-RN").exists()

    def test_missing_timestamp_precision_requires_manual_review_without_gold(
        self, monkeypatch
    ) -> None:
        old_patient, _, case = _create_census_case(
            old_key="OLD-DATEONLY",
            new_key="NEW-DATEONLY",
            old_name="PAULO CESAR",
            new_name="PAULO CESAR",
            old_adm_dt=_dt("2026-12-10T00:00:00"),
        )

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": "ADM-NEW-DATEONLY",
                    "admission_start": "2026-12-10",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={
                "prontuario": "NEW-DATEONLY",
                "nome": "PAULO CESAR",
            },
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.MANUAL_REVIEW_REQUIRED
        assert Patient.objects.filter(pk=old_patient.pk).exists()

    @pytest.mark.parametrize(
        "field_name,old_kwargs,demo_kwargs",
        [
            ("cpf", {"old_cpf": "11122233344"}, {"cpf": "99988877766"}),
            ("cns", {"old_cns": "700000000000001"}, {"cns": "700000000000002"}),
            (
                "date_of_birth",
                {"old_dob": date(1980, 1, 15)},
                {"data_nascimento": "16/01/1980"},
            ),
            (
                "mother_name",
                {"old_mother": "MARIA DAS GRACAS"},
                {"nome_mae": "CLAUDIA REGINA"},
            ),
        ],
    )
    def test_strong_demographic_divergence_fails_closed_to_conflict(
        self,
        monkeypatch,
        field_name: str,
        old_kwargs: dict,
        demo_kwargs: dict,
    ) -> None:
        old_patient, _, case = _create_census_case(
            old_key=f"OLD-C-{field_name}",
            new_key=f"NEW-C-{field_name}",
            old_name="HOMONIMO TESTE",
            new_name="HOMONIMO TESTE",
            old_adm_dt=_dt("2026-12-10T08:15:00"),
            **old_kwargs,
        )

        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": f"ADM-C-{field_name}",
                    "admission_start": "2026-12-10T08:15:00",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={
                "prontuario": f"NEW-C-{field_name}",
                "nome": "HOMONIMO TESTE",
                **demo_kwargs,
            },
        )

        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.CONFLICT
        assert case.resolved_at is not None
        assert case.merge_operation is None
        assert Patient.objects.filter(pk=old_patient.pk).exists()
        assert Patient.objects.filter(
            patient_source_key=f"NEW-C-{field_name}"
        ).exists()


@pytest.mark.django_db(transaction=True)
class TestConcurrentStage2Locking:
    def test_concurrent_worker_completions_never_double_merge(self) -> None:
        old_patient = Patient.objects.create(
            source_system="tasy",
            patient_source_key="OLD-CONC",
            name="CONCORRENTE TESTE",
            cpf="55544433322",
        )
        new_patient = Patient.objects.create(
            source_system="tasy",
            patient_source_key="NEW-CONC",
            name="CONCORRENTE TESTE",
            cpf="55544433322",
        )
        Admission.objects.create(
            patient=old_patient,
            source_system="tasy",
            source_admission_key="ADM-OLD-CONC",
            admission_date=_dt("2026-12-10T08:15:00"),
            ward="UTI A",
            bed="U01",
        )
        Admission.objects.create(
            patient=new_patient,
            source_system="tasy",
            source_admission_key="ADM-NEW-CONC",
            admission_date=_dt("2026-12-10T08:15:00"),
            ward="UTI A",
            bed="U01",
        )
        case = PatientRecordChangeCase.objects.create(
            source_system="tasy",
            old_patient=old_patient,
            new_patient=new_patient,
            old_source_key="OLD-CONC",
            new_source_key="NEW-CONC",
            ward="UTI A",
            bed="U01",
            census_admission_date=date(2026, 12, 10),
            status=PatientRecordChangeCase.Status.PENDING_CONFIRMATION,
        )
        now = timezone.now()
        adm_run = IngestionRun.objects.create(
            status="succeeded",
            intent="admissions_only",
            finished_at=now,
            parameters_json={"patient_record": "NEW-CONC", "intent": "admissions_only"},
        )
        demo_run = IngestionRun.objects.create(
            status="succeeded",
            intent="demographics_only",
            finished_at=now,
            parameters_json={
                "patient_record": "NEW-CONC",
                "intent": "demographics_only",
            },
        )

        barrier = Barrier(2)
        errors: list[BaseException] = []
        results: list[object] = []

        def _worker(run_obj: IngestionRun) -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                res = evaluate_pending_record_change_for_key(
                    patient_record="NEW-CONC",
                    source_system="tasy",
                    run=run_obj,
                )
                results.append(res)
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)
            finally:
                close_old_connections()

        t1 = Thread(target=_worker, args=(adm_run,))
        t2 = Thread(target=_worker, args=(demo_run,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert not errors
        assert PatientMergeOperation.objects.filter(
            keep_patient_id=new_patient.pk
        ).count() == 1
        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.AUTO_MERGED
        assert not Patient.objects.filter(pk=old_patient.pk).exists()
        assert len([r for r in results if r is not None]) == 1

    def test_r3_superseded_key_after_auto_merge_stops_retrying(
        self, monkeypatch
    ) -> None:
        old_patient, _, case = _create_census_case(
            old_key="OLD-E2E",
            new_key="NEW-E2E",
            old_cpf="33322211100",
        )
        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[
                {
                    "admission_key": "ADM-NEW-E2E",
                    "admission_start": "2026-12-10T08:15:00",
                    "admission_end": None,
                    "ward": "UTI A",
                    "bed": "U01",
                }
            ],
            demographics_payload={
                "prontuario": "NEW-E2E",
                "nome": "JOAO DA SILVA",
                "cpf": "33322211100",
            },
        )
        case.refresh_from_db()
        assert case.status == PatientRecordChangeCase.Status.AUTO_MERGED

        batch = CensusExecutionBatch.objects.create(status="running")
        dead_run = IngestionRun.objects.create(
            status="queued",
            intent="admissions_only",
            batch=batch,
            parameters_json={"patient_record": "OLD-E2E", "intent": "admissions_only"},
        )
        _run_persistent_worker_for_key(
            monkeypatch,
            admissions_payload=[],
            demographics_payload={},
        )
        dead_run.refresh_from_db()
        assert dead_run.status == "failed"
        assert dead_run.failure_reason == "superseded_patient_key"
        assert dead_run.next_retry_at is None
