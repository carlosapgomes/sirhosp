"""Targeted stale-pair apply through the real CLI (RSDP-S4, R1/R2/R4/R5).

Every scenario drives ``remediate_stale_admission_pairs --apply`` on the
isolated test database with synthetic fixtures and the RSDP-S2 source session
boundary doubled (browser handle, login bridge and credentials only). The
command, the source reader/provider, the pair decision, the merge, the audit
and the existing rollback commands are real.

Covered here:

- R1/R2: apply authorization, the five-pair cap without a validated canary and
  the operator-attested canary reference that unlocks up to twenty;
- R3/R5: fresh recapture per apply invocation (a previous source check never
  authorizes a write), the batch provenance payload and the real batch/
  operation rollback, including both canonical pair orientations;
- R4/R6: mixed capture refusals apply only the confirmed subset, zero eligible
  pairs produce no audit, excluded cohorts keep their cases, and output/audit
  never disclose identity, source keys or rendered dates.

No portal, credential or real patient data participates.
"""

from __future__ import annotations

import re
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import CommandError, call_command
from django.db import connection, connections, transaction

import apps.patients.stale_pair_apply as stale_pair_apply_module
from apps.clinical_docs.models import ClinicalEvent
from apps.ingestion.extractors import stale_pair_source_confirmation as provider_module
from apps.ingestion.extractors.legacy_session_bootstrap import LegacyBootstrapError
from apps.ingestion.management.commands import process_ingestion_runs
from apps.ingestion.management.commands import (
    remediate_stale_admission_pairs as command_module,
)
from apps.ingestion.models import IngestionRun
from apps.patients.backfill import rollback_backfill_batch
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    AdmissionSourceAlias,
    Patient,
    ReconciliationEvent,
    StaleAdmissionCase,
)
from apps.summaries.models import SummaryRun
from tests.unit.test_stale_pair_source_confirmation import (
    SyntheticReading,
    admission_row,
    demographics_payload,
    install_session,
    scripted_page,
)

TZ_LOCAL = ZoneInfo("America/Bahia")
DAY = "2026-05-01"
CLOSED_DAY = "2026-05-03"
COMMAND = "remediate_stale_admission_pairs"
ROLLBACK_COMMAND = "rollback_admission_reconciliation"
OPERATION = "stale-admission-pair-remediation"
SOURCE_CAPTURED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
SOURCE_SENTINEL = "SENTINELA-PRIVADA-DO-PAR"
RENDERED_START = "01/05/2026"
RENDERED_END = "03/05/2026"

requires_postgres = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="row-level locking behavior requires PostgreSQL",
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
    *,
    ward: str = "SETOR SINTETICO",
    bed: str = "LEITO 1",
) -> Admission:
    return Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=key,
        admission_date=start,
        discharge_date=end,
        source_patient_reference=f"PRONT-{key}",
        ward=ward,
        bed=bed,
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


@dataclass(frozen=True)
class PairFixture:
    patient: Patient
    open_row: Admission
    closed_row: Admission
    case: StaleAdmissionCase

    @property
    def lower(self) -> Admission:
        return min(self.open_row, self.closed_row, key=lambda row: row.pk)

    @property
    def higher(self) -> Admission:
        return max(self.open_row, self.closed_row, key=lambda row: row.pk)


def _make_pair(record: str, *, open_lower: bool = True) -> PairFixture:
    """One eligible pair on the date-only source contract used by RSDP-S2."""
    patient = _make_patient(record)
    start = _midnight(DAY)
    end = _midnight(CLOSED_DAY)
    if open_lower:
        open_row = _make_admission(patient, f"{record}-OPEN", start)
        closed_row = _make_admission(patient, f"{record}-CLOSED", start, end)
    else:
        closed_row = _make_admission(patient, f"{record}-CLOSED", start, end)
        open_row = _make_admission(patient, f"{record}-OPEN", start)
    case = _make_case(open_row)
    return PairFixture(
        patient=patient,
        open_row=open_row,
        closed_row=closed_row,
        case=case,
    )


def _make_complex_group(record: str) -> tuple[Patient, list[Admission], StaleAdmissionCase]:
    """A three-row group excluded by D1; its open case must stay open."""
    patient = _make_patient(record)
    start = _midnight(DAY)
    opened = _make_admission(patient, f"{record}-OPEN", start)
    _make_admission(
        patient, f"{record}-CLOSED-A", start, _midnight(CLOSED_DAY)
    )
    _make_admission(
        patient, f"{record}-CLOSED-B", start, _dt("2026-05-04T10:00:00")
    )
    case = _make_case(opened)
    return patient, [opened], case


def _make_event(admission: Admission) -> ClinicalEvent:
    return ClinicalEvent.objects.create(
        admission=admission,
        patient=admission.patient,
        event_identity_key=f"SENTINELA-EVENT-{admission.pk}",
        content_hash=f"hash-{admission.pk}",
        happened_at=_dt("2026-05-02T08:00:00"),
        profession_type="medica",
        content_text=SOURCE_SENTINEL,
    )


def _make_alias(admission: Admission, key: str) -> AdmissionSourceAlias:
    return AdmissionSourceAlias.objects.create(
        admission=admission,
        source_system=admission.source_system,
        alias_key=key,
    )


def _snapshot() -> dict:
    """Structural state that a refused apply must not change."""
    return {
        "admissions": tuple(
            Admission.all_objects.order_by("pk").values_list(
                "pk",
                "patient_id",
                "admission_date",
                "discharge_date",
                "ward",
                "bed",
                "merged_into_id",
                "updated_at",
            )
        ),
        "patients": tuple(
            Patient.objects.order_by("pk").values_list("pk", "updated_at")
        ),
        "cases": tuple(
            StaleAdmissionCase.objects.order_by("pk").values_list(
                "pk", "admission_id", "resolved_at", "resolution_reason", "updated_at"
            )
        ),
        "aliases": tuple(
            AdmissionSourceAlias.objects.order_by("pk").values_list(
                "pk", "admission_id", "alias_key"
            )
        ),
        "events": tuple(
            ClinicalEvent.objects.order_by("pk").values_list("pk", "admission_id")
        ),
        "merge_operations": tuple(
            AdmissionMergeOperation.objects.order_by("pk").values_list(
                "pk", "operation_uuid", "rolled_back_at"
            )
        ),
        "reconciliation_events": ReconciliationEvent.objects.count(),
        "ingestion_runs": tuple(
            IngestionRun.objects.order_by("pk").values_list("pk", "status", "intent")
        ),
        "summary_runs": SummaryRun.objects.count(),
    }


def _run(*args: str) -> str:
    out = StringIO()
    call_command(COMMAND, *args, stdout=out)
    return out.getvalue()


APPLY_FLAGS = (
    "--label",
    "canario-sintetico",
    "--backup-ref",
    "bkp-sintetico",
    "--maintenance-confirmed",
)


def _apply(*args: str) -> str:
    return _run("--apply", *args, *APPLY_FLAGS)


def _batch_uuid(output: str) -> str:
    match = re.search(r"batch_uuid=([0-9a-f-]{36})", output)
    assert match is not None, output
    return match.group(1)


def _reading(patient: Patient, **overrides) -> SyntheticReading:
    overrides.setdefault(
        "demographics", demographics_payload(patient.patient_source_key)
    )
    return SyntheticReading(**overrides)


def _mismatched_reading(patient: Patient) -> SyntheticReading:
    return _reading(
        patient,
        rows=(admission_row(start=RENDERED_START, end="04/05/2026"),),
    )


class _SequenceClock:
    """Deterministic clock: scripted instants, clamped at the last one."""

    def __init__(self, instants: Sequence[datetime]) -> None:
        self._instants = list(instants)
        self.calls = 0

    def __call__(self) -> datetime:
        index = min(self.calls, len(self._instants) - 1)
        self.calls += 1
        return self._instants[index]


def _install_source(
    monkeypatch,
    readings: Sequence[SyntheticReading],
    *,
    captured_at: datetime = SOURCE_CAPTURED_AT,
    instants: Sequence[datetime] | None = None,
    **session_kwargs,
) -> dict:
    """Install the RSDP-S2 session doubles and a deterministic command clock.

    The default sequence equals the observation instant, so a successful
    capture is fresh for both the immediate decision and the locked batch
    revalidation.
    """
    page, frame = scripted_page(readings)
    created = install_session(monkeypatch, page, **session_kwargs)
    monkeypatch.setattr(provider_module, "_utc_now", lambda: captured_at)
    monkeypatch.setattr(
        command_module,
        "_utc_now",
        _SequenceClock(
            list(instants)
            if instants is not None
            else [captured_at] * (len(readings) + 2)
        ),
    )
    created.setdefault("handle", None)
    created["page"] = page
    created["frame"] = frame
    return created


def _forbid_source_session(monkeypatch) -> None:
    def _no_session(*args, **kwargs):
        raise AssertionError("the source session must not be created")

    monkeypatch.setattr(provider_module, "PlaywrightSessionHandle", _no_session)


def _forbid_writer(monkeypatch) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError("the ingestion writer must not run during apply")

    monkeypatch.setattr(process_ingestion_runs.Command, "handle", _forbidden)


def _canary_audit(
    batch_uuid: uuid.UUID, *, operation: str | None
) -> AdmissionMergeOperation:
    """A recorded merge-operation batch, optionally without the RSDP marker."""
    payload: dict = {
        "batch_uuid": str(batch_uuid),
        "item_order": 1,
        "label": "historico",
        "backup_ref": "bkp-historico",
    }
    if operation is not None:
        payload["operation"] = operation
    return AdmissionMergeOperation.objects.create(
        canonical_admission_id=1,
        merged_admission_id=2,
        patient_id=1,
        source_fingerprint="f" * 64,
        confirmed_local_date=_dt(DAY).date(),
        relation_manifest={"backfill": payload},
    )


# ---------------------------------------------------------------------------
# R1 - authorization is validated before source access or writes
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyAuthorization:
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("--apply",), "requires an explicit positive --limit"),
            (
                ("--apply", "--limit", "0", *APPLY_FLAGS),
                "--limit must be a positive integer.",
            ),
            (
                ("--apply", "--limit", "6", *APPLY_FLAGS),
                "requires --validated-canary",
            ),
            (
                (
                    "--apply",
                    "--limit",
                    "21",
                    *APPLY_FLAGS,
                    "--validated-canary",
                    "11111111-1111-1111-1111-111111111111",
                ),
                "at most 20",
            ),
            (
                (
                    "--apply",
                    "--limit",
                    "5",
                    "--label",
                    "   ",
                    "--backup-ref",
                    "bkp",
                    "--maintenance-confirmed",
                ),
                "non-empty --label",
            ),
            (
                (
                    "--apply",
                    "--limit",
                    "5",
                    "--label",
                    "lote",
                    "--backup-ref",
                    "   ",
                    "--maintenance-confirmed",
                ),
                "non-empty --backup-ref",
            ),
            (
                ("--apply", "--limit", "5", "--label", "lote", "--backup-ref", "bkp"),
                "--maintenance-confirmed",
            ),
            (
                ("--apply", "--limit", "5", "--dry-run", *APPLY_FLAGS),
                "cannot be combined with --apply",
            ),
            (
                (
                    "--apply",
                    "--limit",
                    "5",
                    "--confirm-source",
                    *APPLY_FLAGS,
                ),
                "cannot be combined with --apply",
            ),
            (
                (
                    "--apply",
                    "--limit",
                    "6",
                    *APPLY_FLAGS,
                    "--validated-canary",
                    "22222222-2222-2222-2222-222222222222",
                ),
                "does not resolve to an intact",
            ),
            (
                (
                    "--apply",
                    "--limit",
                    "5",
                    *APPLY_FLAGS,
                    "--validated-canary",
                    "not-a-uuid",
                ),
                "does not resolve to an intact",
            ),
        ],
    )
    def test_invalid_authorization_is_refused_before_effects(
        self, monkeypatch, args: tuple[str, ...], message: str
    ) -> None:
        _make_pair("9100001")
        _forbid_source_session(monkeypatch)
        _forbid_writer(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _run(*args)

        assert message in str(excinfo.value)
        assert _snapshot() == before

    def test_help_documents_the_whole_apply_contract(self, capsys) -> None:
        with pytest.raises(SystemExit):
            call_command(COMMAND, "--help")
        help_text = capsys.readouterr().out

        for flag in (
            "--dry-run",
            "--confirm-source",
            "--apply",
            "--limit",
            "--label",
            "--backup-ref",
            "--maintenance-confirmed",
            "--validated-canary",
        ):
            assert flag in help_text
        assert "five" in help_text or "5" in help_text

    def test_valid_authorization_reaches_the_source_and_the_batch(
        self, monkeypatch
    ) -> None:
        pair = _make_pair("9100002")
        source = _install_source(monkeypatch, [_reading(pair.patient)])
        _forbid_writer(monkeypatch)

        output = _apply("--limit", "5")

        assert "mode=apply limit=5" in output
        assert "source capture: checked=1 confirmed=1 refused=0" in output
        assert "merges=1 refused=0" in output
        assert source["handle"].start_calls == 1
        assert source["handle"].shutdown_calls == 1


# ---------------------------------------------------------------------------
# R2 - five-pair cap and operator-attested canary reference
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyCanaryCap:
    def test_limit_five_is_allowed_without_a_validated_canary(
        self, monkeypatch
    ) -> None:
        pairs = [_make_pair(f"920000{index}") for index in range(5)]
        _install_source(monkeypatch, [_reading(pair.patient) for pair in pairs])
        _forbid_writer(monkeypatch)

        output = _apply("--limit", "5")

        assert "merges=5 refused=0" in output
        assert AdmissionMergeOperation.objects.count() == 5
        assert AdmissionMergeOperation.objects.filter(
            relation_manifest__backfill__operation=OPERATION
        ).count() == 5

    def test_limit_six_without_a_canary_is_refused_before_the_source(
        self, monkeypatch
    ) -> None:
        for index in range(6):
            _make_pair(f"921000{index}")
        _forbid_source_session(monkeypatch)
        _forbid_writer(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply("--limit", "6")

        assert "requires --validated-canary" in str(excinfo.value)
        assert _snapshot() == before

    def test_limit_twenty_with_an_intact_canary_applies_a_later_batch(
        self, monkeypatch
    ) -> None:
        canary_pairs = [_make_pair(f"922000{index}") for index in range(5)]
        later_pairs = [_make_pair(f"9230{index:03d}") for index in range(20)]
        _install_source(
            monkeypatch, [_reading(pair.patient) for pair in canary_pairs]
        )
        _forbid_writer(monkeypatch)
        canary_output = _apply("--limit", "5")
        canary_batch = _batch_uuid(canary_output)

        _install_source(
            monkeypatch, [_reading(pair.patient) for pair in later_pairs]
        )
        later_output = _apply(
            "--limit", "20", "--validated-canary", canary_batch
        )

        assert "merges=20 refused=0" in later_output
        later_batch = _batch_uuid(later_output)
        assert later_batch != canary_batch
        later_operations = AdmissionMergeOperation.objects.filter(
            relation_manifest__backfill__batch_uuid=later_batch
        )
        assert later_operations.count() == 20
        assert {
            operation.relation_manifest["backfill"]["item_order"]
            for operation in later_operations
        } == set(range(1, 21))
        assert {
            operation.relation_manifest["backfill"]["validated_canary"]
            for operation in later_operations
        } == {canary_batch}

    def test_limit_twenty_one_is_refused_even_with_an_intact_canary(
        self, monkeypatch
    ) -> None:
        canary_pairs = [_make_pair(f"924000{index}") for index in range(5)]
        _install_source(
            monkeypatch, [_reading(pair.patient) for pair in canary_pairs]
        )
        _forbid_writer(monkeypatch)
        canary_batch = _batch_uuid(_apply("--limit", "5"))
        for index in range(16):
            _make_pair(f"9250{index:03d}")
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply("--limit", "21", "--validated-canary", canary_batch)

        assert "at most 20" in str(excinfo.value)
        assert _snapshot() == before

    def test_nonexistent_canary_does_not_unlock_the_larger_limit(
        self, monkeypatch
    ) -> None:
        for index in range(6):
            _make_pair(f"926000{index}")
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply(
                "--limit",
                "6",
                "--validated-canary",
                str(uuid.uuid4()),
            )

        assert "does not resolve to an intact" in str(excinfo.value)
        assert _snapshot() == before

    def test_historical_backfill_batch_does_not_unlock_the_larger_limit(
        self, monkeypatch
    ) -> None:
        for index in range(6):
            _make_pair(f"927000{index}")
        historical_batch = uuid.uuid4()
        _canary_audit(historical_batch, operation=None)
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply("--limit", "6", "--validated-canary", str(historical_batch))

        assert "does not resolve to an intact" in str(excinfo.value)
        assert _snapshot() == before

    def test_batch_of_another_operation_does_not_unlock_the_larger_limit(
        self, monkeypatch
    ) -> None:
        for index in range(6):
            _make_pair(f"928000{index}")
        foreign_batch = uuid.uuid4()
        ReconciliationEvent.objects.create(
            source_kind="discharge_record",
            source_id=1,
            status="pending",
            details_json={
                "backfill": {
                    "batch_uuid": str(foreign_batch),
                    "item_order": 1,
                }
            },
        )
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply("--limit", "6", "--validated-canary", str(foreign_batch))

        assert "does not resolve to an intact" in str(excinfo.value)
        assert _snapshot() == before

    def test_zero_merge_or_malformed_canary_payload_does_not_unlock_the_limit(
        self, monkeypatch
    ) -> None:
        for index in range(6):
            _make_pair(f"928100{index}")
        malformed_batch = uuid.uuid4()
        ReconciliationEvent.objects.create(
            source_kind="discharge_record",
            source_id=1,
            status="pending",
            details_json={
                "backfill": {"batch_uuid": str(malformed_batch)}
            },
        )
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply("--limit", "6", "--validated-canary", str(malformed_batch))

        assert "does not resolve to an intact" in str(excinfo.value)
        assert _snapshot() == before

    def test_reverted_canary_does_not_unlock_the_larger_limit(
        self, monkeypatch
    ) -> None:
        canary_pairs = [_make_pair(f"929000{index}") for index in range(5)]
        _install_source(
            monkeypatch, [_reading(pair.patient) for pair in canary_pairs]
        )
        _forbid_writer(monkeypatch)
        canary_batch = _batch_uuid(_apply("--limit", "5"))
        call_command(ROLLBACK_COMMAND, batch=canary_batch)
        _make_pair("929001")
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _apply("--limit", "6", "--validated-canary", canary_batch)

        assert "does not resolve to an intact" in str(excinfo.value)
        assert _snapshot() == before


# ---------------------------------------------------------------------------
# R2 - the canary is reconfirmed under the batch locks
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@requires_postgres
class TestCanaryRevalidationUnderLocks:
    def test_concurrent_canary_rollback_during_the_lock_wait_aborts(
        self, monkeypatch
    ) -> None:
        """A rollback of the canary cannot land between recheck and commit."""
        canary_pairs = [_make_pair(f"929100{index}") for index in range(2)]
        _install_source(
            monkeypatch, [_reading(pair.patient) for pair in canary_pairs]
        )
        _forbid_writer(monkeypatch)
        canary_batch = uuid.UUID(_batch_uuid(_apply("--limit", "5")))
        canary_operation = (
            AdmissionMergeOperation.objects.filter(
                relation_manifest__backfill__batch_uuid=str(canary_batch)
            )
            .order_by("pk")
            .first()
        )
        assert canary_operation is not None

        later_pairs = [_make_pair(f"9292{index:03d}") for index in range(6)]
        _install_source(
            monkeypatch, [_reading(pair.patient) for pair in later_pairs]
        )

        rollback_locked = threading.Event()
        allow_rollback = threading.Event()
        batch_locked = threading.Event()
        rollback_outcome: dict[str, object] = {}
        apply_outcome: dict[str, object] = {}
        apply_output = StringIO()

        original_lock_batch_rows = stale_pair_apply_module._lock_batch_rows

        def lock_then_signal(pairs):
            original_lock_batch_rows(pairs)
            batch_locked.set()

        monkeypatch.setattr(
            stale_pair_apply_module, "_lock_batch_rows", lock_then_signal
        )

        def rollback_canary() -> None:
            try:
                # The rollback holds the operation row lock before the apply
                # acquires it, then completes the real batch rollback once
                # the apply is inside its transaction with the batch locked.
                with transaction.atomic():
                    AdmissionMergeOperation.objects.select_for_update().get(
                        pk=canary_operation.pk
                    )
                    rollback_locked.set()
                    assert allow_rollback.wait(timeout=30)
                    rollback_backfill_batch(batch_uuid=canary_batch)
                rollback_outcome["result"] = "ok"
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                rollback_outcome["error"] = exc
            finally:
                connections.close_all()

        def run_apply() -> None:
            try:
                connections.close_all()
                call_command(
                    COMMAND,
                    "--apply",
                    "--limit",
                    "6",
                    "--validated-canary",
                    str(canary_batch),
                    *APPLY_FLAGS,
                    stdout=apply_output,
                )
                apply_outcome["result"] = "ok"
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                apply_outcome["error"] = exc
            finally:
                connections.close_all()

        rollback_thread = threading.Thread(target=rollback_canary)
        rollback_thread.start()
        try:
            assert rollback_locked.wait(timeout=30)
            apply_thread = threading.Thread(target=run_apply)
            apply_thread.start()
            try:
                assert batch_locked.wait(timeout=60)
            finally:
                allow_rollback.set()
            apply_thread.join(timeout=90)
            assert not apply_thread.is_alive()
        finally:
            allow_rollback.set()
            rollback_thread.join(timeout=90)

        assert not rollback_thread.is_alive()
        assert rollback_outcome == {"result": "ok"}
        assert isinstance(apply_outcome.get("error"), CommandError)
        assert (
            "aborted=true reason=canary_reference_invalid"
            in apply_output.getvalue()
        )
        # The later batch wrote nothing; the canary rollback really landed.
        assert AdmissionMergeOperation.objects.count() == len(canary_pairs)
        for pair in later_pairs:
            pair.open_row.refresh_from_db()
            pair.closed_row.refresh_from_db()
            pair.case.refresh_from_db()
            assert pair.open_row.merged_into_id is None
            assert pair.closed_row.merged_into_id is None
            assert pair.case.resolved_at is None
        canary_operation.refresh_from_db()
        assert canary_operation.rolled_back_at is not None


# ---------------------------------------------------------------------------
# R3/R5 - fresh recapture, mixed refusals and the batch audit
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyRecaptureAndAudit:
    def test_previous_source_check_never_authorizes_apply(self, monkeypatch) -> None:
        pair = _make_pair("9300001")
        source = _install_source(
            monkeypatch, [_reading(pair.patient), _reading(pair.patient)]
        )
        _forbid_writer(monkeypatch)

        confirmation = _run("--confirm-source", "--limit", "1")
        assert "confirmed=1" in confirmation
        assert AdmissionMergeOperation.objects.count() == 0

        output = _apply("--limit", "5")

        assert "source capture: checked=1 confirmed=1 refused=0" in output
        assert "merges=1" in output
        # One source read per invocation: the apply recaptured the pair.
        assert source["frame"].listing_reads == 2

    def test_apply_records_the_batch_provenance_and_resolves_cases(
        self, monkeypatch
    ) -> None:
        pair = _make_pair("9300002")
        _install_source(monkeypatch, [_reading(pair.patient)])
        _forbid_writer(monkeypatch)

        output = _apply("--limit", "5")
        batch_uuid = _batch_uuid(output)

        operation = AdmissionMergeOperation.objects.get()
        payload = operation.relation_manifest["backfill"]
        assert payload["operation"] == OPERATION
        assert payload["batch_uuid"] == batch_uuid
        assert payload["item_order"] == 1
        assert payload["label"] == "canario-sintetico"
        assert payload["backup_ref"] == "bkp-sintetico"
        assert "validated_canary" not in payload
        # The provenance payload is nested; it never becomes a relation key.
        assert "operation" not in operation.relation_manifest
        assert "stale_cases" in operation.relation_manifest

        pair.case.refresh_from_db()
        assert pair.case.resolved_at is not None
        assert (
            pair.case.resolution_reason
            == StaleAdmissionCase.ResolutionReason.EXIT_CONFIRMED
        )
        assert pair.case.admission_id == pair.open_row.pk
        assert pair.higher.pk == operation.merged_admission_id
        merged = Admission.all_objects.get(pk=pair.higher.pk)
        assert merged.merged_into_id == pair.lower.pk

    @pytest.mark.parametrize("open_lower", [True, False])
    def test_both_canonical_orders_preserve_events_aliases_and_cases(
        self, monkeypatch, open_lower: bool
    ) -> None:
        pair = _make_pair("9310001", open_lower=open_lower)
        event = _make_event(pair.higher)
        alias = _make_alias(pair.higher, f"{pair.patient.patient_source_key}-OLD")
        _install_source(monkeypatch, [_reading(pair.patient)])
        _forbid_writer(monkeypatch)

        output = _apply("--limit", "5")

        assert "merges=1" in output
        event.refresh_from_db()
        alias.refresh_from_db()
        pair.case.refresh_from_db()
        assert event.admission_id == pair.lower.pk
        assert alias.admission_id == pair.lower.pk
        assert pair.case.admission_id == pair.open_row.pk
        assert (
            pair.case.resolution_reason
            == StaleAdmissionCase.ResolutionReason.EXIT_CONFIRMED
        )
        assert pair.case.resolved_at is not None
        assert Admission.objects.filter(pk__in=[pair.lower.pk]).exists()
        assert not Admission.objects.filter(pk=pair.higher.pk).exists()

    def test_mixed_capture_refusals_apply_only_the_confirmed_subset(
        self, monkeypatch
    ) -> None:
        confirmed_pair = _make_pair("9320001")
        refused_pair = _make_pair("9320002")
        _install_source(
            monkeypatch,
            [
                _reading(confirmed_pair.patient),
                _mismatched_reading(refused_pair.patient),
            ],
        )
        _forbid_writer(monkeypatch)

        output = _apply("--limit", "2")

        assert "source capture: checked=2 confirmed=1 refused=1" in output
        assert "capture reason=precision_or_period_mismatch count=1" in output
        assert "merges=1 refused=1" in output
        assert AdmissionMergeOperation.objects.count() == 1
        refused_pair.open_row.refresh_from_db()
        refused_pair.closed_row.refresh_from_db()
        refused_pair.case.refresh_from_db()
        assert refused_pair.open_row.merged_into_id is None
        assert refused_pair.closed_row.merged_into_id is None
        assert refused_pair.case.resolved_at is None

    def test_candidate_source_error_is_refused_without_writes(
        self, monkeypatch
    ) -> None:
        pair = _make_pair("9330001")
        _install_source(
            monkeypatch,
            [_reading(pair.patient, navigation_error=RuntimeError(SOURCE_SENTINEL))],
        )
        _forbid_writer(monkeypatch)
        before = _snapshot()

        output = _apply("--limit", "5")

        assert "source capture: checked=1 confirmed=0 refused=1" in output
        assert "capture reason=source_error count=1" in output
        assert "batch_uuid=none merges=0 refused=1" in output
        assert SOURCE_SENTINEL not in output
        assert _snapshot() == before

    def test_systemic_session_failure_aborts_without_writes(
        self, monkeypatch
    ) -> None:
        pair = _make_pair("9330002")
        source = _install_source(
            monkeypatch,
            [_reading(pair.patient)],
            bootstrap_error=LegacyBootstrapError(SOURCE_SENTINEL),
        )
        _forbid_writer(monkeypatch)
        before = _snapshot()
        out = StringIO()

        with pytest.raises(CommandError) as excinfo:
            call_command(
                COMMAND,
                "--apply",
                "--limit",
                "5",
                *APPLY_FLAGS,
                stdout=out,
            )

        assert SOURCE_SENTINEL not in str(excinfo.value)
        assert "source capture: aborted=true" in out.getvalue()
        assert source["handle"].shutdown_calls == 1
        assert _snapshot() == before

    def test_zero_eligible_pairs_create_no_batch_and_no_audit(
        self, monkeypatch
    ) -> None:
        _make_complex_group("9340001")
        source = _install_source(monkeypatch, [])
        _forbid_writer(monkeypatch)
        before = _snapshot()

        output = _apply("--limit", "5")

        assert "eligible=0" in output
        assert "batch_uuid=none merges=0" in output
        assert "Nothing was mutated" in output
        assert source["handle"] is None
        assert _snapshot() == before

    def test_operation_lock_contention_refuses_before_the_source(
        self, monkeypatch
    ) -> None:
        import psycopg
        from django.db import connection

        from apps.patients.stale_pair_remediation import (
            STALE_PAIR_SOURCE_LOCK_KEY,
        )

        pair = _make_pair("9350001")
        source = _install_source(monkeypatch, [_reading(pair.patient)])
        _forbid_writer(monkeypatch)
        before = _snapshot()

        settings = connection.settings_dict
        other = psycopg.connect(
            host=settings["HOST"],
            port=settings["PORT"],
            dbname=settings["NAME"],
            user=settings["USER"],
            password=settings["PASSWORD"],
        )
        other.execute("SELECT pg_advisory_lock(%s)", [STALE_PAIR_SOURCE_LOCK_KEY])
        try:
            output = _apply("--limit", "5")
        finally:
            other.execute(
                "SELECT pg_advisory_unlock(%s)", [STALE_PAIR_SOURCE_LOCK_KEY]
            )
            other.close()

        assert "reason=source_lock_held" in output
        assert source["handle"] is None
        assert _snapshot() == before

    def test_excluded_cohorts_keep_their_cases_and_links(self, monkeypatch) -> None:
        first = _make_pair("9360001")
        second = _make_pair("9360002")
        complex_patient, complex_rows, complex_case = _make_complex_group("9360003")
        _install_source(
            monkeypatch,
            [_reading(first.patient), _reading(second.patient)],
        )
        _forbid_writer(monkeypatch)
        excluded_before = {
            "admissions": tuple(
                Admission.all_objects.filter(
                    patient=complex_patient
                ).order_by("pk").values_list(
                    "pk",
                    "admission_date",
                    "discharge_date",
                    "merged_into_id",
                    "updated_at",
                )
            ),
            "case": (
                complex_case.resolved_at,
                complex_case.resolution_reason,
                complex_case.updated_at,
            ),
        }
        open_cases_before = StaleAdmissionCase.objects.filter(
            resolved_at__isnull=True
        ).count()
        assert open_cases_before == 3

        output = _apply("--limit", "3")

        assert "excluded=1" in output
        assert "merges=2" in output
        assert StaleAdmissionCase.objects.filter(
            resolved_at__isnull=True
        ).count() == 1
        complex_case.refresh_from_db()
        assert (
            complex_case.resolved_at,
            complex_case.resolution_reason,
            complex_case.updated_at,
        ) == excluded_before["case"]
        assert tuple(
            Admission.all_objects.filter(patient=complex_patient)
            .order_by("pk")
            .values_list(
                "pk",
                "admission_date",
                "discharge_date",
                "merged_into_id",
                "updated_at",
            )
        ) == excluded_before["admissions"]
        assert Admission.all_objects.get(pk=complex_rows[0].pk).merged_into_id is None

    def test_output_and_audit_keep_identity_and_source_content_private(
        self, monkeypatch
    ) -> None:
        pair = _make_pair("9370001")
        _make_event(pair.higher)
        _install_source(monkeypatch, [_reading(pair.patient)])
        _forbid_writer(monkeypatch)

        output = _apply("--limit", "5")

        assert pair.patient.patient_source_key not in output
        assert pair.patient.name not in output
        assert pair.open_row.source_admission_key not in output
        assert pair.closed_row.source_admission_key not in output
        assert pair.open_row.source_patient_reference not in output
        assert RENDERED_START not in output
        assert RENDERED_END not in output
        assert SOURCE_SENTINEL not in output
        assert "canario-sintetico" not in output
        assert "bkp-sintetico" not in output

        audit = "\n".join(
            str(operation.relation_manifest)
            for operation in AdmissionMergeOperation.objects.all()
        )
        assert pair.patient.patient_source_key not in audit
        assert pair.patient.name not in audit
        assert pair.open_row.source_admission_key not in audit
        assert pair.closed_row.source_admission_key not in audit
        assert SOURCE_SENTINEL not in audit


# ---------------------------------------------------------------------------
# R5 - the existing rollback commands operate on the applied batch
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyRollback:
    def test_batch_rollback_restores_both_pairs_and_their_cases(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9400001", open_lower=True)
        second = _make_pair("9400002", open_lower=False)
        first_event = _make_event(first.higher)
        second_event = _make_event(second.higher)
        first_alias = _make_alias(first.higher, "9400001-OLD")
        second_alias = _make_alias(second.higher, "9400002-OLD")
        before = {
            admission.pk: (
                admission.admission_date,
                admission.discharge_date,
                admission.merged_into_id,
            )
            for admission in Admission.all_objects.filter(
                pk__in=[
                    first.open_row.pk,
                    first.closed_row.pk,
                    second.open_row.pk,
                    second.closed_row.pk,
                ]
            )
        }
        cases_before = {
            case.pk: (case.admission_id, case.resolved_at, case.resolution_reason, case.updated_at)
            for case in (first.case, second.case)
        }
        _install_source(
            monkeypatch,
            [_reading(first.patient), _reading(second.patient)],
        )
        _forbid_writer(monkeypatch)
        batch_uuid = _batch_uuid(_apply("--limit", "5"))

        out = StringIO()
        call_command(ROLLBACK_COMMAND, batch=batch_uuid, stdout=out)

        assert f"batch_uuid={batch_uuid}" in out.getvalue()
        assert "merge_operations=2" in out.getvalue()
        for admission in Admission.all_objects.filter(pk__in=before):
            assert (
                admission.admission_date,
                admission.discharge_date,
                admission.merged_into_id,
            ) == before[admission.pk]
        for case in (first.case, second.case):
            case.refresh_from_db()
            assert (
                case.admission_id,
                case.resolved_at,
                case.resolution_reason,
                case.updated_at,
            ) == cases_before[case.pk]
        for event, pair in ((first_event, first), (second_event, second)):
            event.refresh_from_db()
            assert event.admission_id == pair.higher.pk
        for alias, pair in ((first_alias, first), (second_alias, second)):
            alias.refresh_from_db()
            assert alias.admission_id == pair.higher.pk
        assert not AdmissionMergeOperation.objects.filter(
            rolled_back_at__isnull=True
        ).exists()

    def test_operation_rollback_restores_exactly_one_pair(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9410001")
        second = _make_pair("9410002")
        _install_source(
            monkeypatch,
            [_reading(first.patient), _reading(second.patient)],
        )
        _forbid_writer(monkeypatch)
        _apply("--limit", "5")
        operations = list(AdmissionMergeOperation.objects.order_by("pk"))
        target = operations[0]

        out = StringIO()
        call_command(
            ROLLBACK_COMMAND,
            operation=str(target.operation_uuid),
            stdout=out,
        )

        assert f"operation_uuid={target.operation_uuid}" in out.getvalue()
        target.refresh_from_db()
        other = operations[1]
        other.refresh_from_db()
        assert target.rolled_back_at is not None
        assert other.rolled_back_at is None
        assert Admission.all_objects.get(
            pk=target.merged_admission_id
        ).merged_into_id is None
        assert Admission.all_objects.get(
            pk=other.merged_admission_id
        ).merged_into_id == other.canonical_admission_id

    def test_later_case_mutation_blocks_the_whole_batch_rollback(
        self, monkeypatch
    ) -> None:
        first = _make_pair("9420001")
        second = _make_pair("9420002")
        _install_source(
            monkeypatch,
            [_reading(first.patient), _reading(second.patient)],
        )
        _forbid_writer(monkeypatch)
        batch_uuid = _batch_uuid(_apply("--limit", "5"))
        first.case.refresh_from_db()
        first.case.resolved_at = _dt("2026-06-01T00:00:00")
        first.case.save(update_fields=["resolved_at", "updated_at"])
        before = _snapshot()

        with pytest.raises(CommandError):
            call_command(ROLLBACK_COMMAND, batch=batch_uuid)

        assert _snapshot() == before
        assert not AdmissionMergeOperation.objects.filter(
            rolled_back_at__isnull=False
        ).exists()


# ---------------------------------------------------------------------------
# R6 - no ingestion or summary work is started by the batch
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyDoesNotStartFollowUpWork:
    def test_merge_does_not_enqueue_runs_or_summaries(self, monkeypatch) -> None:
        pair = _make_pair("9500001")
        _install_source(monkeypatch, [_reading(pair.patient)])
        _forbid_writer(monkeypatch)
        before = _snapshot()

        output = _apply("--limit", "5")

        assert "merges=1" in output
        assert IngestionRun.objects.count() == len(before["ingestion_runs"])
        assert SummaryRun.objects.count() == before["summary_runs"]
