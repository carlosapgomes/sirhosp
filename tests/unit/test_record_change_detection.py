"""Unit tests for Stage 1 record-change detection and R3 dead-key short-circuit."""

from __future__ import annotations

from datetime import date, datetime
from io import StringIO
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.census.models import BedStatus, CensusSnapshot
from apps.census.services import process_census_snapshot
from apps.ingestion.extractors.patient_flow_snapshot import (
    EncounterRecency,
    PatientFlowSnapshot,
)
from apps.ingestion.models import CensusExecutionBatch, IngestionRun
from apps.ingestion.services import (
    PRIORITY_NEW_INPATIENT,
    PRIORITY_NORMAL,
    PRIORITY_RECORD_CHANGE,
)
from apps.patients.models import (
    Admission,
    Patient,
    PatientRecordChangeCase,
    PatientSourceAlias,
)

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
    rows = [
        CensusSnapshot(
            captured_at=captured_at,
            ingestion_run=run,
            setor=f"SETOR FILLER {i:03d}",
            leito=f"FL{i:03d}",
            prontuario="",
            nome="DESOCUPADO",
            especialidade="",
            bed_status=BedStatus.EMPTY,
        )
        for i in range(missing)
    ]
    CensusSnapshot.objects.bulk_create(rows)


@pytest.mark.django_db
class TestStage1RecordChangeDetection:
    def test_detects_brand_new_patient_and_prioritizes_record_change(self) -> None:
        old_patient = Patient.objects.create(
            source_system="tasy",
            patient_source_key="OLD-101",
            name="JOSE CARLOS DA SILVA",
        )
        Admission.objects.create(
            patient=old_patient,
            source_system="tasy",
            source_admission_key="ADM-OLD-101",
            admission_date=_dt("2026-12-10T08:15:00"),
            ward="UTI A",
            bed="L01",
        )

        t1 = _dt("2026-12-11T08:00:00")
        run1 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t1,
            ingestion_run=run1,
            setor="UTI A",
            leito="L01",
            prontuario="OLD-101",
            nome="JOSE CARLOS DA SILVA",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t1, run=run1, exclude={"UTI A"})

        t2 = _dt("2026-12-11T09:00:00")
        run2 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t2,
            ingestion_run=run2,
            setor="UTI A",
            leito="L01",
            prontuario="NEW-202",
            nome="  José Carlos   da Silva ",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t2, run=run2, exclude={"UTI A"})

        result = process_census_snapshot(run_id=run2.pk)
        assert result["rejected"] is False
        assert result["patients_new"] == 1

        new_patient = Patient.objects.get(
            source_system="tasy", patient_source_key="NEW-202"
        )
        case = PatientRecordChangeCase.objects.get(
            old_source_key="OLD-101", new_source_key="NEW-202"
        )
        assert case.status == PatientRecordChangeCase.Status.PENDING_CONFIRMATION
        assert case.old_patient == old_patient
        assert case.new_patient == new_patient
        assert case.ward == "UTI A"
        assert case.bed == "L01"
        assert case.census_admission_date == date(2026, 12, 10)
        assert case.detected_run == run2

        adm_run = IngestionRun.objects.get(
            intent="admissions_only",
            parameters_json__patient_record="NEW-202",
        )
        demo_run = IngestionRun.objects.get(
            intent="demographics_only",
            parameters_json__patient_record="NEW-202",
        )
        assert adm_run.priority == PRIORITY_RECORD_CHANGE
        assert demo_run.priority == PRIORITY_RECORD_CHANGE

    def test_detects_pre_existing_definitive_patient_with_zero_open_admissions(
        self,
    ) -> None:
        old_patient = Patient.objects.create(
            source_system="tasy",
            patient_source_key="OLD-PROV-1",
            name="MARIA APARECIDA",
        )
        Admission.objects.create(
            patient=old_patient,
            source_system="tasy",
            source_admission_key="ADM-OLD-PROV",
            admission_date=_dt("2026-12-10T10:00:00"),
            ward="ENF B",
            bed="B05",
        )

        # Pre-existing definitive Patient row from a past closed episode.
        existing_new = Patient.objects.create(
            source_system="tasy",
            patient_source_key="DEF-900",
            name="MARIA APARECIDA",
            cpf="11122233344",
        )
        Admission.objects.create(
            patient=existing_new,
            source_system="tasy",
            source_admission_key="ADM-OLD-CLOSED",
            admission_date=_dt("2025-05-01T08:00:00"),
            discharge_date=_dt("2025-05-05T12:00:00"),
        )

        t1 = _dt("2026-12-11T08:00:00")
        run1 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t1,
            ingestion_run=run1,
            setor="ENF B",
            leito="B05",
            prontuario="OLD-PROV-1",
            nome="MARIA APARECIDA",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t1, run=run1, exclude={"ENF B"})

        t2 = _dt("2026-12-11T09:00:00")
        run2 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t2,
            ingestion_run=run2,
            setor="ENF B",
            leito="B05",
            prontuario="DEF-900",
            nome="MARIA APARECIDA",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t2, run=run2, exclude={"ENF B"})

        result = process_census_snapshot(run_id=run2.pk)
        assert result["patients_new"] == 0

        case = PatientRecordChangeCase.objects.get(
            old_source_key="OLD-PROV-1", new_source_key="DEF-900"
        )
        assert case.status == PatientRecordChangeCase.Status.PENDING_CONFIRMATION
        assert case.new_patient == existing_new

        adm_run = IngestionRun.objects.get(
            intent="admissions_only",
            parameters_json__patient_record="DEF-900",
        )
        assert adm_run.priority == PRIORITY_RECORD_CHANGE

    def test_ambiguous_bed_multiple_candidates_does_not_open_case(self) -> None:
        for idx in ("1", "2"):
            p = Patient.objects.create(
                source_system="tasy",
                patient_source_key=f"OLD-AMB-{idx}",
                name="ANA PAULA LIMA",
            )
            Admission.objects.create(
                patient=p,
                source_system="tasy",
                source_admission_key=f"ADM-AMB-{idx}",
                admission_date=_dt("2026-12-10T08:00:00"),
                ward="UTI C",
                bed="C02",
            )

        t1 = _dt("2026-12-11T08:00:00")
        run1 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t1,
            ingestion_run=run1,
            setor="UTI C",
            leito="C02",
            prontuario="OLD-AMB-1",
            nome="ANA PAULA LIMA",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        CensusSnapshot.objects.create(
            captured_at=t1,
            ingestion_run=run1,
            setor="UTI C",
            leito="C02",
            prontuario="OLD-AMB-2",
            nome="ANA PAULA LIMA",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t1, run=run1, exclude={"UTI C"})

        t2 = _dt("2026-12-11T09:00:00")
        run2 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t2,
            ingestion_run=run2,
            setor="UTI C",
            leito="C02",
            prontuario="NEW-AMB-3",
            nome="ANA PAULA LIMA",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t2, run=run2, exclude={"UTI C"})

        process_census_snapshot(run_id=run2.pk)
        assert PatientRecordChangeCase.objects.count() == 0

        adm_run = IngestionRun.objects.get(
            intent="admissions_only",
            parameters_json__patient_record="NEW-AMB-3",
        )
        assert adm_run.priority == PRIORITY_NEW_INPATIENT

    def test_negative_guards_incomplete_snapshot_still_present_and_open_admission(
        self,
    ) -> None:
        old_present = Patient.objects.create(
            source_system="tasy",
            patient_source_key="OLD-STILL-HERE",
            name="PEDRO HENRIQUE",
        )
        Admission.objects.create(
            patient=old_present,
            source_system="tasy",
            source_admission_key="ADM-STILL",
            admission_date=_dt("2026-12-10T08:00:00"),
            ward="ENF A",
            bed="A01",
        )

        # New patient already has an open admission -> excluded from Stage 1
        already_open = Patient.objects.create(
            source_system="tasy",
            patient_source_key="ALREADY-OPEN",
            name="PEDRO HENRIQUE",
        )
        Admission.objects.create(
            patient=already_open,
            source_system="tasy",
            source_admission_key="ADM-ALREADY-OPEN",
            admission_date=_dt("2026-12-10T08:00:00"),
        )

        t1 = _dt("2026-12-11T08:00:00")
        run1 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t1,
            ingestion_run=run1,
            setor="ENF A",
            leito="A01",
            prontuario="OLD-STILL-HERE",
            nome="PEDRO HENRIQUE",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t1, run=run1, exclude={"ENF A"})

        # Rejected incomplete snapshot must not trigger detection
        t_inc = _dt("2026-12-11T08:30:00")
        run_inc = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t_inc,
            ingestion_run=run_inc,
            setor="ENF A",
            leito="A01",
            prontuario="NEW-NEVER",
            nome="PEDRO HENRIQUE",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        rejected = process_census_snapshot(run_id=run_inc.pk)
        assert rejected["rejected"] is True
        assert PatientRecordChangeCase.objects.count() == 0

        # Complete snapshot where OLD-STILL-HERE moved to another bed (did not vanish)
        # and ALREADY-OPEN took A01 -> neither triggers Stage 1.
        t2 = _dt("2026-12-11T09:00:00")
        run2 = IngestionRun.objects.create(
            status="succeeded", intent="census_extraction"
        )
        CensusSnapshot.objects.create(
            captured_at=t2,
            ingestion_run=run2,
            setor="ENF A",
            leito="A01",
            prontuario="ALREADY-OPEN",
            nome="PEDRO HENRIQUE",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        CensusSnapshot.objects.create(
            captured_at=t2,
            ingestion_run=run2,
            setor="ENF A",
            leito="A02",
            prontuario="OLD-STILL-HERE",
            nome="PEDRO HENRIQUE",
            data_internacao="10/12/2026",
            bed_status=BedStatus.OCCUPIED,
        )
        _add_filler_snapshots(captured_at=t2, run=run2, exclude={"ENF A"})

        process_census_snapshot(run_id=run2.pk)
        assert PatientRecordChangeCase.objects.count() == 0
        open_run = IngestionRun.objects.get(
            intent="admissions_only",
            parameters_json__patient_record="ALREADY-OPEN",
        )
        assert open_run.priority == PRIORITY_NORMAL


@pytest.mark.django_db
class TestDeadKeyShortCircuit:
    def test_empty_admissions_on_aliased_key_stops_retry(self, monkeypatch) -> None:
        canonical = Patient.objects.create(
            source_system="tasy",
            patient_source_key="NEW-KEY-999",
            name="CARLOS EDUARDO",
        )
        PatientSourceAlias.objects.create(
            patient=canonical,
            source_system="tasy",
            alias_key="OLD-DEAD-999",
        )
        batch = CensusExecutionBatch.objects.create(status="running")
        run = IngestionRun.objects.create(
            status="queued",
            intent="admissions_only",
            batch=batch,
            max_attempts=3,
            parameters_json={
                "patient_record": "OLD-DEAD-999",
                "intent": "admissions_only",
            },
        )

        adapter = MagicMock()
        adapter.ensure_session_ready.return_value = True
        adapter.get_admission_snapshot.return_value = []
        adapter.cleanup_after_failure.return_value = None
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

        run.refresh_from_db()
        batch.refresh_from_db()
        assert run.status == "failed"
        assert run.failure_reason == "superseded_patient_key"
        assert run.next_retry_at is None
        assert run.finished_at is not None
        assert batch.status == "failed"
        adapter.cleanup_after_failure.assert_called_once()
        adapter.get_patient_flow_snapshot.assert_not_called()

    def test_empty_admissions_on_non_aliased_key_keeps_encounter_fallback(
        self, monkeypatch
    ) -> None:
        batch = CensusExecutionBatch.objects.create(status="running")
        run = IngestionRun.objects.create(
            status="queued",
            intent="admissions_only",
            batch=batch,
            parameters_json={
                "patient_record": "FRESH-KEY-111",
                "intent": "admissions_only",
            },
        )

        adapter = MagicMock()
        adapter.ensure_session_ready.return_value = True
        adapter.get_admission_snapshot.return_value = []
        adapter.get_patient_flow_snapshot.return_value = PatientFlowSnapshot(
            admissions=(),
            latest_encounter_date=timezone.localdate(),
            encounter_recency=EncounterRecency.RECENT_CONFIRMED,
        )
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

        run.refresh_from_db()
        assert run.status == "succeeded"
        adapter.get_patient_flow_snapshot.assert_called_once()
