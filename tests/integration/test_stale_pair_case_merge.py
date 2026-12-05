"""Opt-in stale-case resolution inside the source-confirmed merge (RSDP-S3).

Covers the confirmed simple pair of design D5: the explicit opt-in resolves
the open suspicion cases attached to either pair row as ``exit_confirmed`` in
the same transaction as the merge, records the structural case transitions in
the existing ``stale_cases`` manifest entry, and leaves every default caller
untouched. All fixtures are synthetic; no production source is ever
contacted.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

import pytest

import apps.patients.admission_merge as admission_merge_module
from apps.ingestion.models import IngestionRun
from apps.patients.admission_merge import (
    STALE_CASE_TRANSITIONS_KEY,
    STALE_CASE_TRANSITIONS_VERSION,
    AdmissionSourceConfirmation,
    SourceEpisode,
    StaleCaseResolutionRefused,
    merge_admissions,
    source_confirmation_fingerprint,
)
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    Patient,
    StaleAdmissionCase,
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


def _case_state(case: StaleAdmissionCase) -> dict:
    """Structural expectation of one case, in the audit's own shape."""

    def _utc(value: datetime | None) -> str | None:
        return value.astimezone(dt_timezone.utc).isoformat() if value else None

    return {
        "resolved_at": _utc(case.resolved_at),
        "resolution_reason": str(case.resolution_reason or ""),
        "updated_at": _utc(case.updated_at),
    }


def _confirmation(
    *,
    local_date: str = "2026-05-01",
    admission_end: str | None = "2026-05-03T10:00:00",
) -> AdmissionSourceConfirmation:
    return AdmissionSourceConfirmation(
        patient_record="P_STALE_1",
        local_admission_date=datetime.fromisoformat(local_date).date(),
        captured_at=_dt("2026-05-04T12:00:00"),
        failed=False,
        episodes=(
            SourceEpisode(
                source_admission_key="ADM_SOURCE",
                admission_start=_dt("2026-05-01T08:00:00"),
                admission_end=_dt(admission_end) if admission_end else None,
            ),
        ),
    )


def _merge(
    first: Admission,
    second: Admission,
    *,
    resolve_stale_cases: bool = True,
    admission_end: str | None = "2026-05-03T10:00:00",
) -> AdmissionMergeOperation:
    confirmation = _confirmation(admission_end=admission_end)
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


def _open_lower_pair() -> tuple[Patient, Admission, Admission]:
    """Open row first: the open episode is the oldest canonical row."""
    patient = _make_patient("P_STALE_1")
    open_row = _make_admission(patient, "ADM_OPEN", "2026-05-01T08:00:00")
    closed_row = _make_admission(
        patient, "ADM_CLOSED", "2026-05-01T08:00:00", "2026-05-03T10:00:00"
    )
    return patient, open_row, closed_row


def _closed_lower_pair() -> tuple[Patient, Admission, Admission]:
    """Closed row first: the open row is the newer incorporated one."""
    patient = _make_patient("P_STALE_1")
    closed_row = _make_admission(
        patient, "ADM_CLOSED", "2026-05-01T08:00:00", "2026-05-03T10:00:00"
    )
    open_row = _make_admission(patient, "ADM_OPEN", "2026-05-01T08:00:00")
    return patient, closed_row, open_row


# ---------------------------------------------------------------------------
# R1: opt-in completes both rows in the merge transaction
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestOptInResolvesPairCases:
    def test_open_canonical_row_resolves_cases_of_both_rows(self) -> None:
        _, open_row, closed_row = _open_lower_pair()
        open_case = _open_case(open_row)
        closed_case = _open_case(closed_row)

        operation = _merge(first=closed_row, second=open_row)

        assert operation.canonical_admission_id == open_row.pk
        assert operation.merged_admission_id == closed_row.pk
        open_case.refresh_from_db()
        closed_case.refresh_from_db()
        for case in (open_case, closed_case):
            assert case.resolved_at is not None
            assert case.resolution_reason == "exit_confirmed"
        # FK KEEP: no case was reparented, duplicated or deleted.
        assert open_case.admission_id == open_row.pk
        assert closed_case.admission_id == closed_row.pk
        assert StaleAdmissionCase.objects.count() == 2

    def test_incorporated_open_row_resolves_its_case(self) -> None:
        _, closed_row, open_row = _closed_lower_pair()
        open_case = _open_case(open_row)
        closed_case = _open_case(closed_row)

        operation = _merge(first=open_row, second=closed_row)

        assert operation.canonical_admission_id == closed_row.pk
        assert operation.merged_admission_id == open_row.pk
        open_case.refresh_from_db()
        closed_case.refresh_from_db()
        assert open_case.resolved_at is not None
        assert open_case.resolution_reason == "exit_confirmed"
        assert closed_case.resolved_at is not None
        assert open_case.admission_id == open_row.pk
        assert closed_case.admission_id == closed_row.pk

    def test_previously_resolved_case_is_not_touched(self) -> None:
        _, open_row, closed_row = _open_lower_pair()
        open_case = _open_case(open_row)
        resolved_case = _open_case(closed_row)
        resolved_case.resolved_at = _dt("2026-04-30T09:00:00")
        resolved_case.resolution_reason = (
            StaleAdmissionCase.ResolutionReason.REAPPEARED
        )
        resolved_case.save(
            update_fields=["resolved_at", "resolution_reason", "updated_at"]
        )
        resolved_case.refresh_from_db()
        preserved = (
            resolved_case.resolved_at,
            resolved_case.resolution_reason,
            resolved_case.updated_at,
        )

        operation = _merge(first=closed_row, second=open_row)

        open_case.refresh_from_db()
        resolved_case.refresh_from_db()
        assert open_case.resolved_at is not None
        assert (
            resolved_case.resolved_at,
            resolved_case.resolution_reason,
            resolved_case.updated_at,
        ) == preserved
        transitions = operation.relation_manifest["stale_cases"][
            STALE_CASE_TRANSITIONS_KEY
        ]
        resolved_ids = {entry["case_id"] for entry in transitions["resolved"]}
        assert resolved_ids == {open_case.pk}

    def test_cases_outside_the_pair_are_not_resolved(self) -> None:
        other_patient = _make_patient("P_OTHER")
        other_admission = _make_admission(
            other_patient, "ADM_OTHER", "2026-05-01T08:00:00"
        )
        other_case = _open_case(other_admission)
        _, open_row, closed_row = _open_lower_pair()
        _open_case(open_row)

        _merge(first=closed_row, second=open_row)

        other_case.refresh_from_db()
        assert other_case.resolved_at is None
        assert other_case.resolution_reason == ""

    def test_open_canonical_episode_refuses_without_mutation(self) -> None:
        patient = _make_patient("P_STALE_1")
        first_open = _make_admission(patient, "ADM_OPEN_A", "2026-05-01T08:00:00")
        second_open = _make_admission(patient, "ADM_OPEN_B", "2026-05-01T08:00:00")
        first_case = _open_case(first_open)
        second_case = _open_case(second_open)

        with pytest.raises(StaleCaseResolutionRefused):
            _merge(first=second_open, second=first_open, admission_end=None)

        first_open.refresh_from_db()
        second_open.refresh_from_db()
        first_case.refresh_from_db()
        second_case.refresh_from_db()
        assert first_open.discharge_date is None
        assert second_open.discharge_date is None
        assert first_open.merged_into_id is None
        assert second_open.merged_into_id is None
        assert first_case.resolved_at is None
        assert second_case.resolved_at is None
        assert AdmissionMergeOperation.objects.count() == 0


# ---------------------------------------------------------------------------
# R3: the audit carries the versioned transition section at creation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCaseTransitionAudit:
    def test_audit_records_structural_before_and_after(self) -> None:
        _, open_row, closed_row = _open_lower_pair()
        open_case = _open_case(open_row)
        closed_case = _open_case(closed_row)
        before_updated = open_case.updated_at

        operation = _merge(first=closed_row, second=open_row)

        entry = operation.relation_manifest["stale_cases"]
        assert entry["disposition"] == "keep-attached-to-merged-row"
        transitions = entry[STALE_CASE_TRANSITIONS_KEY]
        assert transitions["version"] == STALE_CASE_TRANSITIONS_VERSION
        boundary = {item["case_id"]: item for item in transitions["cases"]}
        assert set(boundary) == {open_case.pk, closed_case.pk}
        for case in (open_case, closed_case):
            case.refresh_from_db()
            item = boundary[case.pk]
            assert item["admission_id"] == case.admission_id
            assert item["after"] == _case_state(case)
            assert item["after"]["resolved_at"] is not None
            assert item["after"]["resolution_reason"] == "exit_confirmed"
            # The structural payload never carries identity or clinical text.
            assert set(item["after"]) == {
                "resolved_at",
                "resolution_reason",
                "updated_at",
            }
        recorded = {item["case_id"]: item for item in transitions["resolved"]}
        assert set(recorded) == {open_case.pk, closed_case.pk}
        for item in recorded.values():
            assert item["before"]["resolved_at"] is None
            assert item["before"]["resolution_reason"] == ""
            assert set(item["before"]) == {
                "resolved_at",
                "resolution_reason",
                "updated_at",
            }
        # The recorded before-state is the real pre-merge state.
        assert recorded[open_case.pk]["before"]["updated_at"] == (
            before_updated.astimezone(dt_timezone.utc).isoformat()
        )
        dumped = repr(operation.relation_manifest).lower()
        for forbidden in (
            "paciente ",
            "p_stale_1",
            "pront-",
            "adm_open",
            "adm_closed",
            "adm_source",
        ):
            assert forbidden not in dumped

    def test_audit_records_previously_resolved_case_boundary(self) -> None:
        _, open_row, closed_row = _open_lower_pair()
        open_case = _open_case(open_row)
        resolved_case = _open_case(closed_row)
        resolved_case.resolved_at = _dt("2026-04-30T09:00:00")
        resolved_case.resolution_reason = (
            StaleAdmissionCase.ResolutionReason.REAPPEARED
        )
        resolved_case.save(
            update_fields=["resolved_at", "resolution_reason", "updated_at"]
        )
        resolved_case.refresh_from_db()

        operation = _merge(first=closed_row, second=open_row)

        transitions = operation.relation_manifest["stale_cases"][
            STALE_CASE_TRANSITIONS_KEY
        ]
        boundary = {item["case_id"]: item for item in transitions["cases"]}
        assert set(boundary) == {open_case.pk, resolved_case.pk}
        # A case already resolved before the merge is audited with its
        # ownership and post-merge state, so reparenting or altering it
        # later is drift instead of an invisible change.
        assert boundary[resolved_case.pk]["admission_id"] == closed_row.pk
        assert boundary[resolved_case.pk]["after"] == _case_state(
            resolved_case
        )
        # The merge records a before-state only for the cases it changed.
        assert {item["case_id"] for item in transitions["resolved"]} == {
            open_case.pk
        }

    def test_audit_has_no_new_top_level_relation_key(self) -> None:
        _, open_row, closed_row = _open_lower_pair()
        _open_case(open_row)

        operation = _merge(first=closed_row, second=open_row)

        assert STALE_CASE_TRANSITIONS_KEY not in operation.relation_manifest
        assert "stale_cases" in operation.relation_manifest

    def test_default_merge_keeps_cases_open_and_legacy_manifest(self) -> None:
        _, open_row, closed_row = _open_lower_pair()
        closed_case = _open_case(closed_row)
        open_case = _open_case(open_row)

        operation = _merge(
            first=closed_row, second=open_row, resolve_stale_cases=False
        )

        open_case.refresh_from_db()
        closed_case.refresh_from_db()
        assert open_case.resolved_at is None
        assert closed_case.resolved_at is None
        entry = operation.relation_manifest["stale_cases"]
        assert set(entry) == {"disposition", "attached", "attached_ids"}
        assert entry["attached_ids"] == [closed_case.pk]


# ---------------------------------------------------------------------------
# R3: any injected failure leaves zero partial mutations
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAtomicity:
    def test_case_resolution_failure_rolls_the_whole_merge_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, open_row, closed_row = _open_lower_pair()
        open_case = _open_case(open_row)
        closed_case = _open_case(closed_row)

        def boom(**kwargs: object) -> dict:
            raise RuntimeError("injected case resolution failure")

        monkeypatch.setattr(
            admission_merge_module, "_resolve_pair_stale_cases", boom
        )
        with pytest.raises(RuntimeError):
            _merge(first=closed_row, second=open_row)

        open_row.refresh_from_db()
        closed_row.refresh_from_db()
        open_case.refresh_from_db()
        closed_case.refresh_from_db()
        assert open_row.discharge_date is None
        assert closed_row.merged_into_id is None
        assert open_case.resolved_at is None
        assert closed_case.resolved_at is None
        assert AdmissionMergeOperation.objects.count() == 0

    def test_audit_creation_failure_rolls_the_whole_merge_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, open_row, closed_row = _open_lower_pair()
        open_case = _open_case(open_row)

        def boom(*args: object, **kwargs: object) -> object:
            raise RuntimeError("injected audit creation failure")

        monkeypatch.setattr(AdmissionMergeOperation.objects, "create", boom)
        with pytest.raises(RuntimeError):
            _merge(first=closed_row, second=open_row)

        open_row.refresh_from_db()
        closed_row.refresh_from_db()
        open_case.refresh_from_db()
        assert open_row.discharge_date is None
        assert closed_row.merged_into_id is None
        assert open_case.resolved_at is None
        assert AdmissionMergeOperation.objects.count() == 0
