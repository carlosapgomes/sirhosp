"""Unit tests for record-change observability in pipeline health (Slice 004)."""

from __future__ import annotations

import io
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command

from apps.ingestion import pipeline_health
from apps.ingestion.models import IngestionRun
from apps.ingestion.pipeline_health import (
    BatchInvariants,
    ExtractionCoverageStats,
    FreshnessStats,
    FullSyncStats,
    HealthConfig,
    HealthResult,
    QueueStats,
    ReconciliationHealthStats,
    evaluate_pipeline_health,
)
from apps.ingestion.services import (
    PRIORITY_NEW_INPATIENT,
    PRIORITY_NORMAL,
    PRIORITY_RECORD_CHANGE,
)
from apps.patients.models import Patient, PatientRecordChangeCase

pytestmark = pytest.mark.django_db

TZ_LOCAL = ZoneInfo("America/Bahia")
NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=TZ_LOCAL)

SENTINEL_OLD_KEY = "PRIV-OLD-REC-901"
SENTINEL_NEW_KEY = "PRIV-NEW-REC-902"
SENTINEL_BAD_KEY = "PRIV-BAD-REC-903"
SENTINEL_LATENCY_KEY = "PRIV-LAT-REC-904"
SENTINEL_PATIENT_NAME = "PRIV-PACIENTE-SIGILOSO-S4"


def _create_admissions_run(
    *,
    patient_record: str,
    status: str = "succeeded",
    failure_reason: str = "",
    priority: int = PRIORITY_NORMAL,
    queued_at: datetime | None = None,
    finished_at: datetime | None = None,
    intent: str = "admissions_only",
) -> IngestionRun:
    effective_finished = finished_at or (NOW - timedelta(minutes=10))
    effective_queued = queued_at or (effective_finished - timedelta(seconds=5))
    return IngestionRun.objects.create(
        intent=intent,
        status=status,
        failure_reason=failure_reason,
        priority=priority,
        queued_at=effective_queued,
        finished_at=effective_finished,
        parameters_json={"patient_record": patient_record, "intent": intent},
    )


def _create_record_change_case(
    *,
    old_key: str,
    new_key: str,
    status: str,
    resolved: bool,
) -> PatientRecordChangeCase:
    old_patient = Patient.objects.create(
        patient_source_key=old_key,
        source_system="tasy",
        name=SENTINEL_PATIENT_NAME,
    )
    new_patient = Patient.objects.create(
        patient_source_key=new_key,
        source_system="tasy",
        name=SENTINEL_PATIENT_NAME,
    )
    return PatientRecordChangeCase.objects.create(
        source_system="tasy",
        old_patient=old_patient,
        new_patient=new_patient,
        old_source_key=old_key,
        new_source_key=new_key,
        status=status,
        resolved_at=NOW - timedelta(minutes=5) if resolved else None,
    )


class TestRecordChangeHealthStatsContract:
    def test_no_collect_pipeline_health_wrapper_exists(self):
        assert not hasattr(pipeline_health, "collect_pipeline_health")

    def test_health_result_defaults_record_change_and_is_frozen(self):
        from apps.ingestion.pipeline_health import RecordChangeHealthStats

        default_result = HealthResult(
            window_hours=24,
            invariants=BatchInvariants(),
            queue=QueueStats(),
            full_sync=FullSyncStats(),
            freshness=FreshnessStats(),
            reconciliation=ReconciliationHealthStats(
                backlog=(),
                duplicate_pairs=0,
                open_outside_census=0,
                coverage=ExtractionCoverageStats(),
            ),
        )
        assert default_result.record_change == RecordChangeHealthStats()
        with pytest.raises(FrozenInstanceError):
            default_result.record_change.open_count = 1  # type: ignore[misc]

    def test_by_status_and_open_count_reflect_record_change_cases(self):
        _create_record_change_case(
            old_key=f"{SENTINEL_OLD_KEY}-1",
            new_key=f"{SENTINEL_NEW_KEY}-1",
            status=PatientRecordChangeCase.Status.PENDING_CONFIRMATION,
            resolved=False,
        )
        _create_record_change_case(
            old_key=f"{SENTINEL_OLD_KEY}-2",
            new_key=f"{SENTINEL_NEW_KEY}-2",
            status=PatientRecordChangeCase.Status.MANUAL_REVIEW_REQUIRED,
            resolved=False,
        )
        _create_record_change_case(
            old_key=f"{SENTINEL_OLD_KEY}-3",
            new_key=f"{SENTINEL_NEW_KEY}-3",
            status=PatientRecordChangeCase.Status.AUTO_MERGED,
            resolved=True,
        )
        _create_record_change_case(
            old_key=f"{SENTINEL_OLD_KEY}-4",
            new_key=f"{SENTINEL_NEW_KEY}-4",
            status=PatientRecordChangeCase.Status.CONFLICT,
            resolved=True,
        )
        _create_record_change_case(
            old_key=f"{SENTINEL_OLD_KEY}-5",
            new_key=f"{SENTINEL_NEW_KEY}-5",
            status=PatientRecordChangeCase.Status.AUTO_MERGED,
            resolved=True,
        )

        result = evaluate_pipeline_health(HealthConfig(), now=NOW)
        assert result.record_change.open_count == 2
        assert dict(result.record_change.by_status) == {
            "pending_confirmation": 1,
            "auto_merged": 2,
            "manual_review_required": 1,
            "conflict": 1,
            "dismissed": 0,
        }
        assert result.healthy is True
        assert result.violations == ()


class TestRepeatedInvalidPayloadAndMirrorLatency:
    def test_repeated_invalid_payload_counts_only_3_plus_consecutive_in_window(
        self,
    ):
        base = NOW - timedelta(hours=2)

        # Record 1: 3 consecutive invalid_payload -> counted once
        for offset in (0, 10, 20):
            _create_admissions_run(
                patient_record=f"{SENTINEL_BAD_KEY}-hit-3",
                status="failed",
                failure_reason="invalid_payload",
                finished_at=base + timedelta(minutes=offset),
            )

        # Record 2: 4 consecutive invalid_payload -> still counted once (distinct)
        for offset in (0, 10, 20, 30):
            _create_admissions_run(
                patient_record=f"{SENTINEL_BAD_KEY}-hit-4",
                status="failed",
                failure_reason="invalid_payload",
                finished_at=base + timedelta(minutes=offset),
            )

        # Record 3: 2 invalid_payload, 1 succeeded, 2 invalid_payload -> NOT counted
        for offset, status, reason in (
            (0, "failed", "invalid_payload"),
            (10, "failed", "invalid_payload"),
            (20, "succeeded", ""),
            (30, "failed", "invalid_payload"),
            (40, "failed", "invalid_payload"),
        ):
            _create_admissions_run(
                patient_record=f"{SENTINEL_BAD_KEY}-broken-success",
                status=status,
                failure_reason=reason,
                finished_at=base + timedelta(minutes=offset),
            )

        # Record 4: 2 invalid_payload, 1 timeout, 2 invalid_payload -> NOT counted
        for offset, reason in (
            (0, "invalid_payload"),
            (10, "invalid_payload"),
            (20, "timeout"),
            (30, "invalid_payload"),
            (40, "invalid_payload"),
        ):
            _create_admissions_run(
                patient_record=f"{SENTINEL_BAD_KEY}-broken-timeout",
                status="failed",
                failure_reason=reason,
                finished_at=base + timedelta(minutes=offset),
            )

        # Record 5: 3 invalid_payload on full_sync -> NOT counted (admissions_only only)
        for offset in (0, 10, 20):
            _create_admissions_run(
                patient_record=f"{SENTINEL_BAD_KEY}-fullsync",
                status="failed",
                failure_reason="invalid_payload",
                intent="full_sync",
                finished_at=base + timedelta(minutes=offset),
            )

        # Record 6: 3 invalid_payload outside window -> NOT counted
        old_base = NOW - timedelta(hours=30)
        for offset in (0, 10, 20):
            _create_admissions_run(
                patient_record=f"{SENTINEL_BAD_KEY}-stale",
                status="failed",
                failure_reason="invalid_payload",
                finished_at=old_base + timedelta(minutes=offset),
            )

        result = evaluate_pipeline_health(HealthConfig(window_hours=24), now=NOW)
        assert result.record_change.repeated_invalid_payload_records == 2
        assert result.healthy is True
        assert result.violations == ()

    def test_mirror_latency_p95_returns_none_when_empty(self):
        # Normal priority or failed runs must not produce a latency sample.
        _create_admissions_run(
            patient_record=SENTINEL_LATENCY_KEY,
            status="succeeded",
            priority=PRIORITY_NORMAL,
            queued_at=NOW - timedelta(seconds=60),
            finished_at=NOW - timedelta(seconds=10),
        )
        _create_admissions_run(
            patient_record=SENTINEL_LATENCY_KEY,
            status="failed",
            failure_reason="timeout",
            priority=PRIORITY_NEW_INPATIENT,
            queued_at=NOW - timedelta(seconds=60),
            finished_at=NOW - timedelta(seconds=10),
        )
        _create_admissions_run(
            patient_record=SENTINEL_LATENCY_KEY,
            status="succeeded",
            intent="full_sync",
            priority=PRIORITY_NEW_INPATIENT,
            queued_at=NOW - timedelta(seconds=60),
            finished_at=NOW - timedelta(seconds=10),
        )

        result = evaluate_pipeline_health(HealthConfig(window_hours=24), now=NOW)
        assert result.record_change.new_inpatient_mirror_latency_p95_seconds is None

    def test_mirror_latency_p95_calculates_windowed_new_inpatient_and_record_change(
        self,
    ):
        # 20 samples of 1..20 seconds -> 95th percentile is 19.0 seconds.
        for seconds in range(1, 21):
            finished = NOW - timedelta(minutes=15)
            priority = (
                PRIORITY_RECORD_CHANGE if seconds == 19 else PRIORITY_NEW_INPATIENT
            )
            _create_admissions_run(
                patient_record=f"{SENTINEL_LATENCY_KEY}-{seconds}",
                status="succeeded",
                priority=priority,
                queued_at=finished - timedelta(seconds=seconds),
                finished_at=finished,
            )

        # Outside window sample with 999s must be ignored.
        old_finished = NOW - timedelta(hours=30)
        _create_admissions_run(
            patient_record=f"{SENTINEL_LATENCY_KEY}-old",
            status="succeeded",
            priority=PRIORITY_NEW_INPATIENT,
            queued_at=old_finished - timedelta(seconds=999),
            finished_at=old_finished,
        )

        result = evaluate_pipeline_health(HealthConfig(window_hours=24), now=NOW)
        assert (
            result.record_change.new_inpatient_mirror_latency_p95_seconds
            == pytest.approx(19.0)
        )
        assert result.healthy is True
        assert result.violations == ()


class TestCheckPipelineHealthRecordChangeRendering:
    def test_command_renders_aggregate_summary_without_phi(self, monkeypatch):
        fixed_now = NOW
        monkeypatch.setattr(
            "apps.ingestion.pipeline_health.timezone.now", lambda: fixed_now
        )
        _create_record_change_case(
            old_key=SENTINEL_OLD_KEY,
            new_key=SENTINEL_NEW_KEY,
            status=PatientRecordChangeCase.Status.PENDING_CONFIRMATION,
            resolved=False,
        )
        for offset in (0, 10, 20):
            _create_admissions_run(
                patient_record=SENTINEL_BAD_KEY,
                status="failed",
                failure_reason="invalid_payload",
                finished_at=fixed_now - timedelta(minutes=30 - offset),
            )
        _create_admissions_run(
            patient_record=SENTINEL_LATENCY_KEY,
            status="succeeded",
            priority=PRIORITY_NEW_INPATIENT,
            queued_at=fixed_now - timedelta(seconds=45),
            finished_at=fixed_now - timedelta(seconds=15),
        )

        out = io.StringIO()
        err = io.StringIO()
        before_cases = PatientRecordChangeCase.objects.count()
        before_runs = IngestionRun.objects.count()
        before_patients = Patient.objects.count()

        result = evaluate_pipeline_health(HealthConfig(), now=fixed_now)
        call_command("check_ingestion_pipeline_health", stdout=out, stderr=err)
        stdout = out.getvalue()
        combined = stdout + err.getvalue() + repr(result.record_change)

        assert PatientRecordChangeCase.objects.count() == before_cases
        assert IngestionRun.objects.count() == before_runs
        assert Patient.objects.count() == before_patients

        assert "record_change:" in stdout
        assert "open=1" in stdout
        assert "repeated_invalid_payload_records=1" in stdout
        assert "new_inpatient_mirror_latency_p95_seconds=30.0" in stdout
        assert "pending_confirmation=1" in stdout

        for sentinel in (
            SENTINEL_OLD_KEY,
            SENTINEL_NEW_KEY,
            SENTINEL_BAD_KEY,
            SENTINEL_LATENCY_KEY,
            SENTINEL_PATIENT_NAME,
        ):
            assert sentinel not in combined

    def test_command_renders_none_p95_on_empty_database(self):
        out = io.StringIO()
        call_command("check_ingestion_pipeline_health", stdout=out)
        stdout = out.getvalue()
        assert (
            "record_change: open=0 repeated_invalid_payload_records=0 "
            "new_inpatient_mirror_latency_p95_seconds=none "
            "by_status=pending_confirmation=0,auto_merged=0,"
            "manual_review_required=0,conflict=0,dismissed=0"
        ) in stdout
