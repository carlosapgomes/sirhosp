"""Stale-pair remediation command: local planning only (RSDP-S1, integration).

Proves the real management command over the isolated test database: the
default and ``--dry-run`` invocations print aggregate candidate/exclusion
counts, bound the inspected candidates, mutate no row, timestamp or queue,
never open a source session or call the ingestion writer, and refuse the
source/apply modes before any effect. All fixtures are synthetic.
"""

from __future__ import annotations

from datetime import datetime
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import CommandError, call_command

from apps.ingestion.extractors.playwright_session_handle import (
    PlaywrightSessionHandle,
)
from apps.ingestion.management.commands import process_ingestion_runs
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    AdmissionSourceAlias,
    Patient,
    ReconciliationEvent,
    StaleAdmissionCase,
)
from apps.pending_items.models import PendingItem
from apps.summaries.models import SummaryRun

TZ_LOCAL = ZoneInfo("America/Bahia")
DAY = "2026-05-01"
DISCHARGE = "2026-05-03T10:00:00"
COMMAND = "remediate_stale_admission_pairs"


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


def _make_patient(key: str) -> Patient:
    return Patient.objects.create(
        patient_source_key=key,
        source_system="tasy",
        name=f"PACIENTE SINTETICO {key}",
    )


def _make_admission(
    patient: Patient,
    key: str,
    start: datetime,
    end: datetime | None = None,
) -> Admission:
    return Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=key,
        admission_date=start,
        discharge_date=end,
        source_patient_reference=f"PRONT-REF-{key}",
    )


def _make_case(admission: Admission) -> StaleAdmissionCase:
    run = IngestionRun.objects.create(status="succeeded")
    at = _dt("2026-05-02T06:00:00")
    return StaleAdmissionCase.objects.create(
        admission=admission,
        first_absence_run=run,
        first_absence_at=at,
        last_absence_run=run,
        last_absence_at=at,
    )


def _make_pair(key: str) -> tuple[Admission, Admission]:
    patient = _make_patient(key)
    opened = _make_admission(patient, f"{key}-OPEN", _dt(f"{DAY}T08:00:00"))
    closed = _make_admission(
        patient, f"{key}-CLOSED", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
    )
    _make_case(opened)
    return opened, closed


def _make_complex_group(key: str) -> None:
    patient = _make_patient(key)
    opened = _make_admission(patient, f"{key}-OPEN", _dt(f"{DAY}T08:00:00"))
    _make_admission(patient, f"{key}-CLOSED-A", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE))
    _make_admission(
        patient, f"{key}-CLOSED-B", _dt(f"{DAY}T08:00:00"), _dt("2026-05-04T10:00:00")
    )
    _make_case(opened)


def _snapshot() -> dict:
    """Rows, timestamps and queues that a planning command must not touch."""
    return {
        "admissions": list(
            Admission.all_objects.order_by("pk").values_list(
                "pk", "updated_at", "discharge_date", "merged_into_id"
            )
        ),
        "patients": list(
            Patient.objects.order_by("pk").values_list("pk", "updated_at")
        ),
        "cases": list(
            StaleAdmissionCase.objects.order_by("pk").values_list(
                "pk", "updated_at", "resolved_at", "resolution_reason"
            )
        ),
        "pending_items": list(
            PendingItem.objects.order_by("pk").values_list(
                "pk", "status", "updated_at"
            )
        ),
        "aliases": list(
            AdmissionSourceAlias.objects.order_by("pk").values_list(
                "pk", "admission_id"
            )
        ),
        "ingestion_runs": list(
            IngestionRun.objects.order_by("pk").values_list("pk", "status")
        ),
        "summary_runs": SummaryRun.objects.count(),
        "merge_operations": AdmissionMergeOperation.objects.count(),
        "reconciliation_events": ReconciliationEvent.objects.count(),
    }


def _run(*args: str) -> str:
    out = StringIO()
    call_command(COMMAND, *args, stdout=out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# R3 - default and explicit dry-run: counters only, no source, no mutation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestLocalPlanning:
    def test_default_invocation_prints_aggregate_counts_without_mutation(
        self,
    ) -> None:
        _make_pair("CMD-1")
        _make_complex_group("CMD-2")
        before = _snapshot()

        output = _run()

        assert "mode=dry-run" in output
        assert "inspected=2" in output
        assert "eligible=1" in output
        assert "excluded=1" in output
        assert "exclusion reason=complex_group count=1" in output
        assert "plan_items=1" in output
        assert "Nothing was mutated (dry-run default)." in output
        assert _snapshot() == before
        # Aggregate output never carries patient identity or source keys.
        assert "PACIENTE" not in output
        assert "PRONT-REF" not in output
        assert "CMD-1" not in output

    def test_explicit_dry_run_matches_the_default_mode(self) -> None:
        _make_pair("CMD-3")

        assert _run("--dry-run") == _run()

    def test_limit_bounds_the_inspected_candidates(self) -> None:
        _make_pair("CMD-4")
        _make_pair("CMD-5")
        _make_pair("CMD-6")

        output = _run("--limit", "2")

        assert "limit=2" in output
        assert "candidate_groups=3" in output
        assert "inspected=2" in output
        assert "eligible=2" in output
        assert "truncated=true" in output

    def test_explicit_limit_above_default_reaches_a_later_eligible_pair(
        self, monkeypatch
    ) -> None:
        for index in range(20):
            _make_complex_group(f"CMD-LIMIT-{index:02d}")
        _make_pair("CMD-LIMIT-ELIGIBLE")

        def _no_session(self, *args, **kwargs):
            raise AssertionError("planning must not open a source session")

        def _no_writer(self, *args, **kwargs):
            raise AssertionError("planning must not run the ingestion writer")

        monkeypatch.setattr(PlaywrightSessionHandle, "__init__", _no_session)
        monkeypatch.setattr(process_ingestion_runs.Command, "handle", _no_writer)
        before = _snapshot()

        default_output = _run()
        wider_output = _run("--limit", "21")

        assert "limit=20" in default_output
        assert "candidate_groups=21" in default_output
        assert "inspected=20" in default_output
        assert "eligible=0" in default_output
        assert "excluded=20" in default_output
        assert "truncated=true" in default_output
        assert "exclusion reason=complex_group count=20" in default_output
        assert (
            "limit=21 candidate_groups=21 inspected=21 eligible=1 "
            "excluded=20 truncated=false" in wider_output
        )
        assert "exclusion reason=complex_group count=20" in wider_output
        assert "plan_items=1" in wider_output
        assert _snapshot() == before

    def test_own_higher_pk_alias_is_eligible_without_mutation(self) -> None:
        _, closed = _make_pair("CMD-ALIAS")
        AdmissionSourceAlias.objects.create(
            admission=closed,
            source_system=closed.source_system,
            alias_key=closed.source_admission_key,
        )
        before = _snapshot()

        output = _run()

        assert "eligible=1" in output
        assert "excluded=0" in output
        assert _snapshot() == before

    def test_planning_opens_no_source_session_and_no_writer(self, monkeypatch) -> None:
        _make_pair("CMD-7")

        def _no_session(self, *args, **kwargs):
            raise AssertionError("planning must not open a source session")

        def _no_writer(self, *args, **kwargs):
            raise AssertionError("planning must not run the ingestion writer")

        monkeypatch.setattr(PlaywrightSessionHandle, "__init__", _no_session)
        monkeypatch.setattr(process_ingestion_runs.Command, "handle", _no_writer)

        output = _run()

        assert "eligible=1" in output

    def test_planning_does_not_enqueue_runs_or_follow_ups(self) -> None:
        _make_pair("CMD-8")
        before = _snapshot()

        _run()

        after = _snapshot()
        assert after["ingestion_runs"] == before["ingestion_runs"]
        assert after["summary_runs"] == 0


# ---------------------------------------------------------------------------
# Source/apply modes stay unavailable before any effect
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUnavailableModes:
    @pytest.mark.parametrize(
        "args",
        [
            ("--apply", "--limit", "5", "--label", "x", "--backup-ref", "b"),
            ("--confirm-source", "--limit", "5"),
        ],
    )
    def test_source_and_apply_modes_fail_before_effects(self, args) -> None:
        _make_pair("CMD-9")
        before = _snapshot()

        with pytest.raises(CommandError):
            _run(*args)

        assert _snapshot() == before

    @pytest.mark.parametrize("limit", ["0", "-1", "abc"])
    def test_invalid_limits_are_refused_before_effects(self, limit: str) -> None:
        _make_pair("CMD-10")
        before = _snapshot()

        with pytest.raises(CommandError):
            _run("--limit", limit)

        assert _snapshot() == before
