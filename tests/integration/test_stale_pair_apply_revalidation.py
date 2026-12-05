"""Locked batch revalidation of a confirmed stale-pair apply (RSDP-S4, R3/R4).

The command runs the real source capture, then opens ONE transaction for the
whole confirmed subset. These scenarios prove that a precondition discovered
after the capture — expired confirmation, drifted local state, a newly
inserted third canonical row, equivalent ingestion work or a failing merge —
aborts the entire batch with zero committed merges, zero case transitions and
zero audits. Only the RSDP-S2 session boundary is doubled, plus a provider
wrapper that applies the concurrent drift after the capture and before the
locked batch, which is the exact window D4 protects.

All fixtures are synthetic; no portal, credential or real patient data is
involved.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import CommandError, call_command

import apps.patients.admission_merge as admission_merge_module
import apps.patients.stale_pair_apply as stale_pair_apply_module
from apps.ingestion.extractors import stale_pair_source_confirmation as provider_module
from apps.ingestion.extractors.stale_pair_source_confirmation import (
    StalePairSourceConfirmationProvider,
)
from apps.ingestion.management.commands import process_ingestion_runs
from apps.ingestion.management.commands import (
    remediate_stale_admission_pairs as command_module,
)
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    AdmissionSourceAlias,
    Patient,
    StaleAdmissionCase,
)
from tests.unit.test_stale_pair_source_confirmation import (
    SyntheticReading,
    demographics_payload,
    install_session,
    scripted_page,
)

TZ_LOCAL = ZoneInfo("America/Bahia")
DAY = "2026-05-01"
CLOSED_DAY = "2026-05-03"
COMMAND = "remediate_stale_admission_pairs"
SOURCE_CAPTURED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
APPLY_FLAGS = (
    "--label",
    "lote-sintetico",
    "--backup-ref",
    "bkp-sintetico",
    "--maintenance-confirmed",
)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


def _midnight(day: str) -> datetime:
    return _dt(f"{day}T00:00:00")


def _make_patient(record: str) -> Patient:
    return Patient.objects.create(
        patient_source_key=record,
        source_system="tasy",
        name=f"PACIENTE SINTETICO {record}",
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
        source_patient_reference=f"PRONT-{key}",
        ward="SETOR SINTETICO",
        bed="LEITO 1",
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


def _make_pair(record: str) -> tuple[Patient, Admission, Admission, StaleAdmissionCase]:
    patient = _make_patient(record)
    start = _midnight(DAY)
    end = _midnight(CLOSED_DAY)
    open_row = _make_admission(patient, f"{record}-OPEN", start)
    closed_row = _make_admission(patient, f"{record}-CLOSED", start, end)
    case = _make_case(open_row)
    return patient, open_row, closed_row, case


def _reading(patient: Patient) -> SyntheticReading:
    return SyntheticReading(
        demographics=demographics_payload(patient.patient_source_key)
    )


class _SequenceClock:
    def __init__(self, instants: list[datetime]) -> None:
        self._instants = instants
        self.calls = 0

    def __call__(self) -> datetime:
        index = min(self.calls, len(self._instants) - 1)
        self.calls += 1
        return self._instants[index]


class _MergeExpiryClock:
    """Clock that crosses the D3 ten-minute TTL after the first merge."""

    def __init__(self) -> None:
        self.merges = 0

    def __call__(self) -> datetime:
        if self.merges:
            return SOURCE_CAPTURED_AT + timedelta(minutes=11)
        return SOURCE_CAPTURED_AT


def _install_source(
    monkeypatch,
    readings: list[SyntheticReading],
    *,
    instants: list[datetime] | None = None,
) -> dict:
    page, frame = scripted_page(readings)
    created = install_session(monkeypatch, page)
    monkeypatch.setattr(provider_module, "_utc_now", lambda: SOURCE_CAPTURED_AT)
    monkeypatch.setattr(
        command_module,
        "_utc_now",
        _SequenceClock(
            instants
            if instants is not None
            else [SOURCE_CAPTURED_AT] * (len(readings) + 2)
        ),
    )
    created.setdefault("handle", None)
    created["frame"] = frame
    return created


def _install_drift_after_capture(monkeypatch, drift) -> None:
    """Run ``drift`` after the source capture and before the locked batch."""

    class _DriftProvider:
        def __init__(self) -> None:
            self._inner = StalePairSourceConfirmationProvider()

        @contextmanager
        def open(self):
            with self._inner.open() as reader:
                yield reader
            drift()

    monkeypatch.setattr(
        command_module.Command, "source_provider_class", _DriftProvider
    )


def _forbid_writer(monkeypatch) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError("the ingestion writer must not run during apply")

    monkeypatch.setattr(process_ingestion_runs.Command, "handle", _forbidden)


def _run_apply(out: StringIO) -> None:
    call_command(
        COMMAND,
        "--apply",
        "--limit",
        "2",
        *APPLY_FLAGS,
        stdout=out,
    )


def _assert_no_batch_written(
    pairs: list[tuple[Patient, Admission, Admission, StaleAdmissionCase]],
) -> None:
    assert AdmissionMergeOperation.objects.count() == 0
    for _, open_row, closed_row, case in pairs:
        open_row.refresh_from_db()
        closed_row.refresh_from_db()
        case.refresh_from_db()
        assert open_row.merged_into_id is None
        assert closed_row.merged_into_id is None
        assert open_row.discharge_date is None
        assert case.resolved_at is None
        assert case.resolution_reason == ""


@pytest.mark.django_db
class TestLockedRevalidationAborts:
    def test_expired_confirmation_aborts_the_whole_batch(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9600001")
        second = _make_pair("9600002")
        _install_source(
            monkeypatch,
            [_reading(first[0]), _reading(second[0])],
            instants=[
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT + timedelta(minutes=11),
            ],
        )
        _forbid_writer(monkeypatch)
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        assert "aborted=true reason=batch_precondition_failed" in out.getvalue()
        _assert_no_batch_written([first, second])

    def test_clock_advance_during_the_locked_revalidation_aborts(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9660001")
        second = _make_pair("9660002")
        _install_source(
            monkeypatch,
            [_reading(first[0]), _reading(second[0])],
            instants=[
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT,
                SOURCE_CAPTURED_AT + timedelta(minutes=11),
            ],
        )
        _forbid_writer(monkeypatch)
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        assert "aborted=true reason=batch_precondition_failed" in out.getvalue()
        _assert_no_batch_written([first, second])

    def test_expiration_between_batch_items_rolls_back_the_first_merge(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9670001")
        second = _make_pair("9670002")
        _install_source(
            monkeypatch, [_reading(first[0]), _reading(second[0])]
        )
        clock = _MergeExpiryClock()
        monkeypatch.setattr(command_module, "_utc_now", clock)
        original_merge = stale_pair_apply_module.merge_admissions

        def counting_merge(**kwargs):
            result = original_merge(**kwargs)
            clock.merges += 1
            return result

        monkeypatch.setattr(
            stale_pair_apply_module, "merge_admissions", counting_merge
        )
        _forbid_writer(monkeypatch)
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        # The first merge really executed and the second one was refused by
        # the fresh TTL recheck; the whole batch was then reverted.
        assert clock.merges == 1
        assert "aborted=true reason=batch_precondition_failed" in out.getvalue()
        _assert_no_batch_written([first, second])

    def test_concurrent_local_change_aborts_the_whole_batch(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9610001")
        second = _make_pair("9610002")
        _install_source(
            monkeypatch, [_reading(first[0]), _reading(second[0])]
        )

        def drift() -> None:
            Admission.objects.filter(pk=second[1].pk).update(
                ward="SETOR ALTERADO CONCORRENTE"
            )

        _install_drift_after_capture(monkeypatch, drift)
        _forbid_writer(monkeypatch)
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        assert "aborted=true reason=batch_precondition_failed" in out.getvalue()
        _assert_no_batch_written([first, second])
        assert (
            Admission.objects.get(pk=second[1].pk).ward
            == "SETOR ALTERADO CONCORRENTE"
        )

    def test_third_canonical_row_aborts_the_whole_batch(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9620001")
        second = _make_pair("9620002")
        _install_source(
            monkeypatch, [_reading(first[0]), _reading(second[0])]
        )

        def drift() -> None:
            _make_admission(
                second[0], "9620002-THIRD", _midnight(DAY)
            )

        _install_drift_after_capture(monkeypatch, drift)
        _forbid_writer(monkeypatch)
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        assert "aborted=true reason=batch_precondition_failed" in out.getvalue()
        _assert_no_batch_written([first, second])
        assert Admission.objects.filter(patient=second[0]).count() == 3

    def test_active_equivalent_work_after_capture_aborts_the_batch(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9630001")
        second = _make_pair("9630002")
        _install_source(
            monkeypatch, [_reading(first[0]), _reading(second[0])]
        )

        def drift() -> None:
            IngestionRun.objects.create(
                status="queued",
                intent="admissions_only",
                parameters_json={
                    "patient_record": second[0].patient_source_key,
                    "intent": "admissions_only",
                },
            )

        _install_drift_after_capture(monkeypatch, drift)
        _forbid_writer(monkeypatch)
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        assert "aborted=true reason=batch_precondition_failed" in out.getvalue()
        _assert_no_batch_written([first, second])
        assert IngestionRun.objects.filter(
            status="queued", intent="admissions_only"
        ).count() == 1

    def test_second_item_failure_rolls_the_first_merge_back(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9640001")
        second = _make_pair("9640002")
        source = _install_source(
            monkeypatch, [_reading(first[0]), _reading(second[0])]
        )
        _forbid_writer(monkeypatch)
        original = admission_merge_module._resolve_pair_stale_cases
        calls = {"count": 0}

        def flaky(**kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("injected second merge failure")
            return original(**kwargs)

        monkeypatch.setattr(
            admission_merge_module, "_resolve_pair_stale_cases", flaky
        )
        out = StringIO()

        with pytest.raises(CommandError):
            _run_apply(out)

        # The source capture really happened before the injected failure.
        assert source["handle"] is not None
        assert source["handle"].start_calls == 1
        assert "source capture: checked=2 confirmed=2 refused=0" in out.getvalue()
        assert "aborted=true reason=batch_failed" in out.getvalue()
        assert calls["count"] == 2
        _assert_no_batch_written([first, second])
        assert AdmissionSourceAlias.objects.count() == 0


@pytest.mark.django_db
class TestPreCaptureActiveWork:
    def test_active_equivalent_work_refuses_the_pair_without_a_source_login(
        self, monkeypatch
    ) -> None:
        pair = _make_pair("9650001")
        IngestionRun.objects.create(
            status="running",
            intent="full_sync",
            parameters_json={
                "patient_record": pair[0].patient_source_key,
                "intent": "full_sync",
            },
        )
        page, frame = scripted_page([_reading(pair[0])])
        created = install_session(monkeypatch, page)
        monkeypatch.setattr(
            command_module,
            "_utc_now",
            _SequenceClock([SOURCE_CAPTURED_AT] * 4),
        )
        _forbid_writer(monkeypatch)
        out = StringIO()

        call_command(
            COMMAND,
            "--apply",
            "--limit",
            "2",
            *APPLY_FLAGS,
            stdout=out,
        )

        output = out.getvalue()
        assert "capture reason=active_ingestion_run count=1" in output
        assert "batch_uuid=none merges=0 refused=1" in output
        assert created.get("handle") is None
        assert frame.listing_reads == 0
        _assert_no_batch_written([pair])
