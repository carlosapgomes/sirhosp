"""Unit tests for IngestionRun priority queueing, claiming, and census prioritization."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import models, transaction
from django.utils import timezone

from apps.census.models import BedStatus, CensusSnapshot
from apps.census.services import process_census_snapshot
from apps.ingestion.management.commands.process_ingestion_runs import (
    Command as CurrentWorkerCommand,
)
from apps.ingestion.management.commands.process_ingestion_runs_persistent_session import (
    Command as PersistentWorkerCommand,
)
from apps.ingestion.models import IngestionRun
from apps.patients.models import Admission, Patient


def _add_filler_snapshots(*, captured_at, exclude: set[str], sector_count: int = 40) -> None:
    """Add empty-bed rows so the census completeness gate (40 sectors) passes."""
    missing = max(0, sector_count - len(exclude))
    for i in range(missing):
        CensusSnapshot.objects.create(
            captured_at=captured_at,
            setor=f"SETOR FILLER {i:03d}",
            leito=f"FL{i:03d}",
            prontuario="",
            nome="DESOCUPADO",
            especialidade="",
            bed_status=BedStatus.EMPTY,
        )


@pytest.mark.django_db
class TestIngestionRunPriorityField:
    """R1: IngestionRun.priority field schema and default."""

    def test_priority_field_definition_and_default(self):
        field = IngestionRun._meta.get_field("priority")
        assert isinstance(field, models.SmallIntegerField)
        assert field.default == 0
        assert field.db_index is True

        run = IngestionRun.objects.create(status="queued", intent="admissions_only")
        assert run.priority == 0


@pytest.mark.django_db
class TestPriorityQueueHelpers:
    """R2: Priority constants and queue_*_only_run set/upgrade behavior."""

    def test_priority_constants_exported(self):
        from apps.ingestion.services import (
            PRIORITY_NEW_INPATIENT,
            PRIORITY_NORMAL,
            PRIORITY_RECORD_CHANGE,
        )

        assert PRIORITY_NORMAL == 0
        assert PRIORITY_NEW_INPATIENT == 10
        assert PRIORITY_RECORD_CHANGE == 20

    @pytest.mark.parametrize(
        "helper_name,intent",
        [
            ("queue_admissions_only_run", "admissions_only"),
            ("queue_demographics_only_run", "demographics_only"),
        ],
    )
    def test_queue_helpers_default_and_upgrade_existing_queued_run(self, helper_name, intent):
        from apps.ingestion import services as ingestion_services
        from apps.ingestion.services import (
            PRIORITY_NEW_INPATIENT,
            PRIORITY_NORMAL,
            PRIORITY_RECORD_CHANGE,
        )

        queue_fn = getattr(ingestion_services, helper_name)

        existing = queue_fn(patient_record="PRNT-PRIO-1")
        assert existing.priority == PRIORITY_NORMAL

        # Non-queued or different-intent runs must not be altered on upgrade.
        other_intent = (
            "demographics_only" if intent == "admissions_only" else "admissions_only"
        )
        untouched_intent = IngestionRun.objects.create(
            status="queued",
            intent=other_intent,
            priority=PRIORITY_NORMAL,
            parameters_json={"patient_record": "PRNT-PRIO-1", "intent": other_intent},
        )
        untouched_running = IngestionRun.objects.create(
            status="running",
            intent=intent,
            priority=PRIORITY_NORMAL,
            parameters_json={"patient_record": "PRNT-PRIO-1", "intent": intent},
        )

        # Higher requested priority upgrades matching queued run.
        upgraded_new = queue_fn(
            patient_record="PRNT-PRIO-1",
            priority=PRIORITY_RECORD_CHANGE,
        )
        existing.refresh_from_db()
        untouched_intent.refresh_from_db()
        untouched_running.refresh_from_db()

        assert existing.priority == PRIORITY_RECORD_CHANGE
        assert upgraded_new.priority == PRIORITY_RECORD_CHANGE
        assert untouched_intent.priority == PRIORITY_NORMAL
        assert untouched_running.priority == PRIORITY_NORMAL

        # Lower requested priority never downgrades an already-queued higher run.
        lower_new = queue_fn(
            patient_record="PRNT-PRIO-1",
            priority=PRIORITY_NEW_INPATIENT,
        )
        existing.refresh_from_db()
        assert existing.priority == PRIORITY_RECORD_CHANGE
        assert lower_new.priority == PRIORITY_NEW_INPATIENT


@pytest.mark.django_db
class TestWorkerPriorityClaimOrder:
    """R3: Both workers claim queued runs ordered by (-priority, pk)."""

    @pytest.mark.parametrize(
        "command_cls",
        [PersistentWorkerCommand, CurrentWorkerCommand],
    )
    def test_claim_orders_by_descending_priority_then_pk(self, command_cls):
        from apps.ingestion.services import (
            PRIORITY_NEW_INPATIENT,
            PRIORITY_NORMAL,
            PRIORITY_RECORD_CHANGE,
            queue_admissions_only_run,
        )

        normal_old = queue_admissions_only_run(
            patient_record="P-0", priority=PRIORITY_NORMAL
        )
        new_inpatient_1 = queue_admissions_only_run(
            patient_record="P-10-A", priority=PRIORITY_NEW_INPATIENT
        )
        new_inpatient_2 = queue_admissions_only_run(
            patient_record="P-10-B", priority=PRIORITY_NEW_INPATIENT
        )
        record_change = queue_admissions_only_run(
            patient_record="P-20", priority=PRIORITY_RECORD_CHANGE
        )
        deferred_high = IngestionRun.objects.create(
            status="queued",
            intent="admissions_only",
            priority=PRIORITY_RECORD_CHANGE,
            next_retry_at=timezone.now() + timedelta(minutes=10),
            parameters_json={"patient_record": "P-DEFER", "intent": "admissions_only"},
        )

        claimed_ids: list[int] = []
        while True:
            with transaction.atomic():
                claimed = command_cls._claim_eligible_run()
                if claimed is None:
                    break
                claimed_ids.append(claimed.pk)
                claimed.status = "running"
                claimed.save(update_fields=["status"])

        assert claimed_ids == [
            record_change.pk,
            new_inpatient_1.pk,
            new_inpatient_2.pk,
            normal_old.pk,
        ]
        assert deferred_high.pk not in claimed_ids


@pytest.mark.django_db
class TestCensusSnapshotPriorityAssignment:
    """R4: process_census_snapshot prioritizes occupied patients with 0 open admissions."""

    def test_census_assigns_new_inpatient_priority_only_without_canonical_open_admission(
        self,
    ):
        from apps.ingestion.services import (
            PRIORITY_NEW_INPATIENT,
            PRIORITY_NORMAL,
        )

        now = timezone.now()

        # Patient B: closed canonical admission -> 0 open admissions -> PRIORITY_NEW_INPATIENT
        patient_closed = Patient.objects.create(
            source_system="tasy",
            patient_source_key="PRNT-CLOSED",
            name="PACIENTE FECHADA",
        )
        Admission.objects.create(
            patient=patient_closed,
            source_system="tasy",
            source_admission_key="ADM-CLOSED",
            admission_date=now - timedelta(days=5),
            discharge_date=now - timedelta(days=1),
        )

        # Patient C: only merged open admission -> 0 canonical open -> PRIORITY_NEW_INPATIENT
        patient_merged = Patient.objects.create(
            source_system="tasy",
            patient_source_key="PRNT-MERGED",
            name="PACIENTE MESCLADA",
        )
        canonical_closed = Admission.objects.create(
            patient=patient_merged,
            source_system="tasy",
            source_admission_key="ADM-CAN-CLOSED",
            admission_date=now - timedelta(days=10),
            discharge_date=now - timedelta(days=8),
        )
        Admission.all_objects.create(
            patient=patient_merged,
            source_system="tasy",
            source_admission_key="ADM-MERGED-OPEN",
            admission_date=now - timedelta(days=2),
            discharge_date=None,
            merged_into=canonical_closed,
        )

        # Patient D: canonical open admission -> PRIORITY_NORMAL
        patient_open = Patient.objects.create(
            source_system="tasy",
            patient_source_key="PRNT-OPEN",
            name="PACIENTE ABERTA",
        )
        Admission.objects.create(
            patient=patient_open,
            source_system="tasy",
            source_admission_key="ADM-OPEN",
            admission_date=now - timedelta(days=1),
            discharge_date=None,
        )

        # Patient A: brand new -> PRIORITY_NEW_INPATIENT
        rows = [
            ("UTI 1", "L01", "PRNT-NEW", "PACIENTE NOVA"),
            ("UTI 2", "L02", "PRNT-CLOSED", "PACIENTE FECHADA"),
            ("UTI 3", "L03", "PRNT-MERGED", "PACIENTE MESCLADA"),
            ("UTI 4", "L04", "PRNT-OPEN", "PACIENTE ABERTA"),
        ]
        for setor, leito, pront, nome in rows:
            CensusSnapshot.objects.create(
                captured_at=now,
                setor=setor,
                leito=leito,
                prontuario=pront,
                nome=nome,
                especialidade="CM",
                bed_status=BedStatus.OCCUPIED,
            )
        _add_filler_snapshots(captured_at=now, exclude={r[0] for r in rows})

        result = process_census_snapshot()
        batch_id = result["batch_id"]
        assert batch_id is not None

        expected_priorities = {
            "PRNT-NEW": PRIORITY_NEW_INPATIENT,
            "PRNT-CLOSED": PRIORITY_NEW_INPATIENT,
            "PRNT-MERGED": PRIORITY_NEW_INPATIENT,
            "PRNT-OPEN": PRIORITY_NORMAL,
        }
        for pront, expected_prio in expected_priorities.items():
            for intent in ("admissions_only", "demographics_only"):
                run = IngestionRun.objects.get(
                    batch_id=batch_id,
                    intent=intent,
                    parameters_json__patient_record=pront,
                )
                assert run.priority == expected_prio, (
                    f"{pront} {intent} expected {expected_prio}, got {run.priority}"
                )
