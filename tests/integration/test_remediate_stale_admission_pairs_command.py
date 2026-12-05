"""Stale-pair remediation command: local planning and source confirmation.

RSDP-S1 proves the local, read-only planning mode over the isolated test
database: the default and ``--dry-run`` invocations print aggregate
candidate/exclusion counts, bound the inspected candidates, mutate no row,
timestamp or queue, never open a source session or call the ingestion writer,
and refuse the apply mode before any effect.

RSDP-S2 covers the ``--confirm-source --limit N`` mode in three layers.
``TestSourceConfirmation`` replaces only the session layer (browser handle,
bridge bootstrap and credentials) and serves the source listing through a
scripted ``frame_pol`` double that returns prepared structural rows and proof:
it exercises the provider, the decision and the command output without a
browser. ``tests/unit/test_stale_pair_listing_structure_dom.py`` runs the real
structural read, row parser and completeness classifier against a synthetic
listing rendered by a local headless Chromium, without the command or the
provider. ``TestSourceConfirmationOnRenderedDom`` runs the real command, the
real provider, the real legacy action helpers and the real structural read end
to end against a browser-rendered synthetic DOM, replacing only the same
session layer. The source DOM is synthetic; no portal, login or patient data is
involved. Every scenario also asserts that no clinical row, timestamp, run or
queue changed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.management import CommandError, call_command
from playwright.sync_api import Browser, Page, sync_playwright

from apps.ingestion.extractors import stale_pair_source_confirmation as provider_module
from apps.ingestion.extractors.legacy_navigation import SEL_FRAME_POL
from apps.ingestion.extractors.legacy_session_bootstrap import LegacyBootstrapError
from apps.ingestion.extractors.playwright_session_handle import (
    PlaywrightSessionHandle,
)
from apps.ingestion.historical_extraction import SourceCredentials
from apps.ingestion.management.commands import (
    process_ingestion_runs,
)
from apps.ingestion.management.commands import (
    remediate_stale_admission_pairs as command_module,
)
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
from tests.unit.test_stale_pair_listing_structure_dom import _browser_available
from tests.unit.test_stale_pair_source_confirmation import (
    SyntheticReading,
    admission_row,
    demographics_payload,
    install_session,
    proof_payload,
    scripted_page,
)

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
# Invalid modes are refused before any effect
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRefusedModesBeforeEffects:
    def test_apply_without_the_maintenance_attestation_fails_before_effects(
        self,
    ) -> None:
        _make_pair("CMD-9")
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _run(
                "--apply",
                "--limit",
                "5",
                "--label",
                "x",
                "--backup-ref",
                "b",
            )

        assert "--maintenance-confirmed" in str(excinfo.value)
        assert _snapshot() == before

    @pytest.mark.parametrize("limit", ["0", "-1", "abc"])
    def test_invalid_limits_are_refused_before_effects(self, limit: str) -> None:
        _make_pair("CMD-10")
        before = _snapshot()

        with pytest.raises(CommandError):
            _run("--limit", limit)

        assert _snapshot() == before


# ---------------------------------------------------------------------------
# RSDP-S2 - source confirmation mode
# ---------------------------------------------------------------------------

CONFIRM_PATIENT = "14160147"
SOURCE_CLOSED_DATE = "2026-05-03"
SOURCE_SENTINEL = "SENTINELA-PRIVADA-DA-FONTE"
# Same instant as the module-level constants of the synthetic source helpers.
SOURCE_CAPTURED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _at_midnight(day: str) -> datetime:
    return _dt(f"{day}T00:00:00")


def _make_confirmable_pair(key: str) -> tuple[Admission, Admission, Patient]:
    """Pair whose mirrored period is the date-only source contract."""
    patient = _make_patient(key)
    opened = _make_admission(patient, f"{key}-OPEN", _at_midnight(DAY))
    closed = _make_admission(
        patient, f"{key}-CLOSED", _at_midnight(DAY), _at_midnight(SOURCE_CLOSED_DATE)
    )
    _make_case(opened)
    return opened, closed, patient


def _source_reading(patient: Patient, **overrides) -> SyntheticReading:
    overrides.setdefault(
        "demographics", demographics_payload(patient.patient_source_key)
    )
    return SyntheticReading(**overrides)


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
    inspected_at: datetime = SOURCE_CAPTURED_AT,
    now: datetime | None = None,
    **session_kwargs,
) -> dict:
    """Install a synthetic source session and deterministic instants.

    The returned mapping exposes the scripted page/frame and the
    ``handle`` slot, filled only when the command actually opens the
    one-shot session.
    """
    page, frame = scripted_page(readings)
    created = install_session(monkeypatch, page, **session_kwargs)
    monkeypatch.setattr(provider_module, "_utc_now", lambda: captured_at)
    monkeypatch.setattr(
        command_module,
        "_utc_now",
        _SequenceClock([inspected_at, now or inspected_at]),
    )
    created.setdefault("handle", None)
    created["page"] = page
    created["frame"] = frame
    return created


def _forbid_source_session(monkeypatch) -> None:
    def _no_session(**kwargs):
        raise AssertionError("the source session must not be created")

    monkeypatch.setattr(provider_module, "PlaywrightSessionHandle", _no_session)


def _forbid_persistence_and_jobs(monkeypatch) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError(
            "source confirmation must not persist or schedule anything"
        )

    for name in (
        "persist_admissions_snapshot",
        "upsert_admission_snapshot",
        "queue_demographics_only_run",
        "enqueue_most_recent_admission_full_sync",
    ):
        monkeypatch.setattr(f"apps.ingestion.services.{name}", _forbidden)
    monkeypatch.setattr(process_ingestion_runs.Command, "handle", _forbidden)


@pytest.mark.django_db
class TestSourceConfirmation:
    def test_confirm_source_confirms_a_pair_and_persists_nothing(
        self, monkeypatch
    ) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        source = _install_source(monkeypatch, [_source_reading(patient)])
        _forbid_persistence_and_jobs(monkeypatch)
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "5")

        assert "mode=confirm-source limit=5" in output
        assert "source confirmation: checked=1 confirmed=1 refused=0" in output
        assert "Nothing was persisted (source confirmation only)." in output
        assert _snapshot() == before
        assert source["handle"].start_calls == 1
        assert source["handle"].shutdown_calls == 1
        assert source["frame"].listing_reads == 1
        # Aggregate output only: no identity, source key or rendered date.
        assert CONFIRM_PATIENT not in output
        assert "PACIENTE SINTETICO" not in output
        assert "01/05/2026" not in output
        assert SOURCE_SENTINEL not in output

    def test_partial_listing_that_looks_unique_never_confirms(
        self, monkeypatch
    ) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [
                _source_reading(
                    patient,
                    proof=proof_payload(
                        paginatorPresent=True,
                        paginatorPageLinks=2,
                        paginatorPageIndex=0,
                        paginatorNextEnabled=True,
                    ),
                )
            ],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "checked=1 confirmed=0 refused=1" in output
        assert "confirmation reason=source_capture_paginated count=1" in output
        assert _snapshot() == before

    def test_later_active_page_with_one_link_and_disabled_next_is_refused(
        self, monkeypatch
    ) -> None:
        """Review-1 fail-open: a single link is not proof of the first page."""
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [
                _source_reading(
                    patient,
                    proof=proof_payload(
                        paginatorPresent=True,
                        paginatorPageLinks=1,
                        paginatorPageIndex=2,
                        paginatorNextEnabled=False,
                        configuredTotal=None,
                    ),
                )
            ],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "checked=1 confirmed=0 refused=1" in output
        assert "confirmation reason=source_capture_paginated count=1" in output
        assert _snapshot() == before

    def test_listing_without_paginator_or_declared_total_is_unproven(
        self, monkeypatch
    ) -> None:
        """No paginator and no total: coverage is unproven, never implicit."""
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [
                _source_reading(
                    patient,
                    proof=proof_payload(
                        paginatorPresent=False,
                        paginatorTotal=None,
                        configuredTotal=None,
                    ),
                )
            ],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "checked=1 confirmed=0 refused=1" in output
        assert "confirmation reason=source_capture_paginated count=1" in output
        assert _snapshot() == before

    def test_divergent_source_patient_is_refused(self, monkeypatch) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [
                _source_reading(
                    patient, demographics=demographics_payload("99999999")
                )
            ],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "confirmed=0" in output
        assert "confirmation reason=source_identity_unconfirmed count=1" in output
        assert _snapshot() == before

    def test_divergent_source_period_is_refused(self, monkeypatch) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [
                _source_reading(
                    patient,
                    rows=(admission_row(start="01/05/2026", end="04/05/2026"),),
                )
            ],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "confirmation reason=precision_or_period_mismatch count=1" in output
        assert _snapshot() == before

    def test_expired_capture_is_refused(self, monkeypatch) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [_source_reading(patient)],
            now=SOURCE_CAPTURED_AT + timedelta(minutes=11),
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "confirmation reason=capture_expired count=1" in output
        assert _snapshot() == before

    def test_candidate_source_error_is_refused_and_sanitized(
        self, monkeypatch
    ) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [_source_reading(patient, navigation_error=RuntimeError(SOURCE_SENTINEL))],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "confirmation reason=source_error count=1" in output
        assert "confirmed=0" in output
        assert SOURCE_SENTINEL not in output
        assert CONFIRM_PATIENT not in output
        assert _snapshot() == before

    def test_systemic_session_failure_aborts_the_invocation(
        self, monkeypatch
    ) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        source = _install_source(
            monkeypatch,
            [_source_reading(patient)],
            bootstrap_error=LegacyBootstrapError(SOURCE_SENTINEL),
        )
        before = _snapshot()

        with pytest.raises(CommandError) as excinfo:
            _run("--confirm-source", "--limit", "1")

        assert SOURCE_SENTINEL not in str(excinfo.value)
        assert _snapshot() == before
        assert source["handle"].shutdown_calls == 1

    def test_aborted_invocation_reports_no_aggregate_confirmation(
        self, monkeypatch
    ) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(
            monkeypatch,
            [_source_reading(patient)],
            bootstrap_error=LegacyBootstrapError(SOURCE_SENTINEL),
        )
        out = StringIO()

        with pytest.raises(CommandError):
            call_command(COMMAND, "--confirm-source", "--limit", "1", stdout=out)

        output = out.getvalue()
        assert "aborted=true" in output
        assert "confirmed=1" not in output
        assert SOURCE_SENTINEL not in output

    @pytest.mark.parametrize(
        "args",
        [
            ("--confirm-source",),
            ("--confirm-source", "--limit", "0"),
            ("--confirm-source", "--limit", "-1"),
            ("--confirm-source", "--limit", "21"),
            ("--confirm-source", "--limit", "5", "--dry-run"),
            ("--confirm-source", "--limit", "5", "--apply"),
        ],
    )
    def test_invalid_mode_combinations_are_refused_before_the_source(
        self, monkeypatch, args
    ) -> None:
        _make_confirmable_pair(CONFIRM_PATIENT)
        _forbid_source_session(monkeypatch)
        before = _snapshot()

        with pytest.raises(CommandError):
            _run(*args)

        assert _snapshot() == before

    def test_candidates_are_not_replenished_beyond_the_limit(
        self, monkeypatch
    ) -> None:
        pairs = []
        for index in range(3):
            _, _, patient = _make_confirmable_pair(f"{CONFIRM_PATIENT}{index}")
            pairs.append(patient)
        # A second source read would raise: only one reading is scripted.
        source = _install_source(
            monkeypatch,
            [
                _source_reading(
                    pairs[0],
                    rows=(admission_row(start="01/05/2026", end="04/05/2026"),),
                )
            ],
        )
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        assert "eligible=1" in output
        assert "checked=1 confirmed=0 refused=1" in output
        assert source["frame"].listing_reads == 1
        assert _snapshot() == before

    def test_no_eligible_pair_opens_no_source_session(self, monkeypatch) -> None:
        _make_complex_group("CONF-COMPLEX")
        source = _install_source(monkeypatch, [])
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "5")

        assert "source confirmation: checked=0 confirmed=0 refused=0" in output
        assert source["handle"] is None
        assert _snapshot() == before

    def test_operation_lock_is_released_after_the_invocation(
        self, monkeypatch
    ) -> None:
        import psycopg
        from django.db import connection

        from apps.patients.stale_pair_remediation import (
            STALE_PAIR_SOURCE_LOCK_KEY,
        )

        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        _install_source(monkeypatch, [_source_reading(patient)])

        output = _run("--confirm-source", "--limit", "1")
        assert "confirmed=1" in output

        settings = connection.settings_dict
        other = psycopg.connect(
            host=settings["HOST"],
            port=settings["PORT"],
            dbname=settings["NAME"],
            user=settings["USER"],
            password=settings["PASSWORD"],
        )
        try:
            with other.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s)",
                    [STALE_PAIR_SOURCE_LOCK_KEY],
                )
                row = cursor.fetchone()
                assert row is not None
                assert row[0] is True
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s)",
                    [STALE_PAIR_SOURCE_LOCK_KEY],
                )
        finally:
            other.close()

    def test_refuses_when_another_invocation_holds_the_lock(
        self, monkeypatch
    ) -> None:
        import psycopg
        from django.db import connection

        from apps.patients.stale_pair_remediation import (
            STALE_PAIR_SOURCE_LOCK_KEY,
        )

        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        source = _install_source(monkeypatch, [_source_reading(patient)])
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
            output = _run("--confirm-source", "--limit", "1")
        finally:
            other.execute(
                "SELECT pg_advisory_unlock(%s)", [STALE_PAIR_SOURCE_LOCK_KEY]
            )
            other.close()

        assert "reason=source_lock_held" in output
        assert "confirmed=" not in output
        assert source["handle"] is None
        assert _snapshot() == before


# ---------------------------------------------------------------------------
# RSDP-S2 - end-to-end confirmation on a browser-rendered synthetic DOM
# ---------------------------------------------------------------------------

SYNTHETIC_CREDENTIALS = SourceCredentials(
    url="https://synthetic.invalid.local",
    username="synthetic-operator",
    password="synthetic-not-a-real-password",
)
"""Obviously fake credentials: the real resolver is replaced, never called."""

_CHROMIUM_AVAILABLE = _browser_available()

# Shell of the synthetic source screen. It answers the real production actions
# only: typing the record, clicking "Pesquisa Avançada" (no-op), clicking
# "Internações" (renders the listing of the typed record inside ``frame_pol``)
# and clicking "Dados do Paciente" (reveals the cadastro panel). Everything the
# provider reads afterwards is rendered DOM, never a prepared payload.
_SYNTHETIC_SHELL_TEMPLATE = (
    "<!doctype html><html><body>"
    '<input id="prontuarioInput" type="text">'
    "<nav>"
    '<a id="pesquisa" href="#">Pesquisa Avançada</a>'
    '<a id="internacoes" href="#">Internações</a>'
    "</nav>"
    '<div id="accordionPOL"><div class="ui-treenode-label">'
    '<span id="dados-paciente">Dados do Paciente</span>'
    "</div></div>"
    f'<iframe name="{SEL_FRAME_POL}" title="{SEL_FRAME_POL}"></iframe>'
    "<script>"
    "window.__listingRenders = 0;"
    "const FIXTURES = __FIXTURES__;"
    f'const frameDocument = () => window.frames["{SEL_FRAME_POL}"].document;'
    'document.getElementById("pesquisa").addEventListener('
    '    "click", (event) => event.preventDefault());'
    'document.getElementById("internacoes").addEventListener("click", (event) => {'
    "    event.preventDefault();"
    '    const record = document.getElementById("prontuarioInput").value.trim();'
    "    const target = frameDocument();"
    "    target.open();"
    "    target.write(FIXTURES[record]);"
    "    target.close();"
    "    window.__listingRenders += 1;"
    "});"
    'document.getElementById("dados-paciente").addEventListener('
    '    "click", (event) => {'
    "        event.preventDefault();"
    '        const panel = frameDocument().getElementById("aba_cadastro");'
    '        if (panel) { panel.style.display = "block"; }'
    "    });"
    "</script></body></html>"
)


def _rendered_date(value: str) -> str:
    """Render an ISO day the way the source listing renders a date cell."""
    return datetime.strptime(value, "%Y-%m-%d").strftime("%d/%m/%Y")


def _rendered_admission_row() -> str:
    """One synthetic admission row with the pair's period, as the source shows it."""
    start = _rendered_date(DAY)
    end = _rendered_date(SOURCE_CLOSED_DATE)
    return (
        '<tr data-ri="0" data-rk="SYNTH-ADM-1">'
        f"<td>{start}</td><td>{end}</td>"
        "<td>SETOR SINTETICO</td><td>LEITO 1</td>"
        '<td><a title="Detalhes da Internação" href="#">Detalhes</a></td>'
        "</tr>"
    )


def _rendered_paginator(
    *,
    page_links: tuple[str, ...],
    next_enabled: bool,
    current: str | None,
) -> str:
    """PrimeFaces-shaped paginator whose active page is always the first one."""
    links = "".join(
        f'<a class="ui-paginator-page'
        f'{" ui-state-active" if text == "1" else ""}">{text}</a>'
        for text in page_links
    )
    next_class = "ui-paginator-next"
    aria = ""
    if not next_enabled:
        next_class += " ui-state-disabled"
        aria = ' aria-disabled="true"'
    current_html = (
        f'<span class="ui-paginator-current">{current}</span>' if current else ""
    )
    return (
        f'<div class="ui-paginator">{current_html}{links}'
        f'<a class="{next_class}"{aria}>&#8250;</a></div>'
    )


def _rendered_listing_document(*, record: str, paginator: str) -> str:
    """``frame_pol`` document: the rendered listing plus the cadastro panel.

    The cadastro panel starts hidden and is revealed by the synthetic shell
    when the production action clicks 'Dados do Paciente', so the confirmed
    identity is read from the rendered DOM too.
    """
    return (
        "<html><body>"
        '<div class="ui-datatable" id="tabelaInternacoes">'
        '<table><tbody id="tabelaInternacoes:resultList_data">'
        f"{_rendered_admission_row()}</tbody></table>"
        f"{paginator}"
        "</div>"
        '<div id="aba_cadastro" style="display:none">'
        f'<input id="prontuario:prontuario:inputId" value="{record}">'
        '<input id="nome:nome:inputId" value="PACIENTE SINTETICO">'
        "</div>"
        "</body></html>"
    )


def _synthetic_shell(fixtures: dict[str, str]) -> str:
    """In-memory source screen serving one rendered listing per record."""
    return _SYNTHETIC_SHELL_TEMPLATE.replace("__FIXTURES__", json.dumps(fixtures))


class _RenderedSourceHandle:
    """``PlaywrightSessionHandle`` double that owns a real local Chromium.

    Only the session boundary is replaced: ``start``/``shutdown`` own the
    Playwright lifecycle, so no asyncio loop outlives one invocation, and the
    page handed to the provider is the synthetic shell above. The browser, the
    page and every read performed on it are real.
    """

    def __init__(self, *, profile: Any, headless: bool, shell: str) -> None:
        self.profile = profile
        self.headless = headless
        self._shell = shell
        self.start_calls = 0
        self.shutdown_calls = 0
        self.rendered_listings = 0
        self.rendered_page_links = 0
        self.browser: Browser | None = None
        self.page: Page | None = None
        self._playwright: Any = None

    def start(self) -> None:
        self.start_calls += 1
        self._playwright = sync_playwright().start()
        self.browser = self._playwright.chromium.launch(headless=self.headless)
        self.page = self.browser.new_page()
        self.page.set_content(self._shell)

    def ensure_current_page(self) -> Page | None:
        return self.page

    def is_connected(self) -> bool:
        return self.browser is not None and self.browser.is_connected()

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        page = self.page
        browser = self.browser
        try:
            if page is not None and browser is not None and browser.is_connected():
                # Independent observation of the rendered DOM that drove the
                # decision: proves the scenario is not an empty fixture.
                counters = page.evaluate(
                    "() => ({"
                    "listings: window.__listingRenders,"
                    f"pages: window.frames['{SEL_FRAME_POL}'].document"
                    ".querySelectorAll('.ui-paginator-page').length"
                    "})"
                )
                self.rendered_listings = int(counters["listings"])
                self.rendered_page_links = int(counters["pages"])
        finally:
            if browser is not None:
                browser.close()
            if self._playwright is not None:
                self._playwright.stop()


class _RecordingBridge:
    """``RealHandleBridge`` double: records the bootstrap boundary only."""

    def __init__(
        self, handle: Any, *, credentials: Any = None, login_timeout: int = 60
    ) -> None:
        self.handle = handle
        self.credentials = credentials
        self.login_timeout = login_timeout
        self.bootstrap_calls = 0

    def bootstrap(self) -> None:
        self.bootstrap_calls += 1


class _RenderedSourceSession:
    """Session doubles installed for one real invocation."""

    def __init__(self, fixtures: dict[str, str]) -> None:
        self._fixtures = dict(fixtures)
        self.handles: list[_RenderedSourceHandle] = []
        self.bridges: list[_RecordingBridge] = []

    def handle_factory(
        self, *, profile: Any = None, headless: bool = True
    ) -> _RenderedSourceHandle:
        handle = _RenderedSourceHandle(
            profile=profile,
            headless=headless,
            shell=_synthetic_shell(self._fixtures),
        )
        self.handles.append(handle)
        return handle

    def bridge_factory(
        self, handle: Any, *, credentials: Any = None, login_timeout: int = 60
    ) -> _RecordingBridge:
        bridge = _RecordingBridge(
            handle, credentials=credentials, login_timeout=login_timeout
        )
        self.bridges.append(bridge)
        return bridge


def _install_rendered_source(
    monkeypatch, fixtures: dict[str, str]
) -> _RenderedSourceSession:
    """Replace only the provider's session, login and credential boundaries."""
    session = _RenderedSourceSession(fixtures)

    def _credentials() -> SourceCredentials:
        return SYNTHETIC_CREDENTIALS

    monkeypatch.setattr(
        provider_module, "PlaywrightSessionHandle", session.handle_factory
    )
    monkeypatch.setattr(provider_module, "RealHandleBridge", session.bridge_factory)
    monkeypatch.setattr(provider_module, "resolve_source_credentials", _credentials)
    return session


@pytest.fixture
def allow_sync_django_under_playwright(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scope Django's documented async-unsafe test escape to the browser tests.

    ``sync_playwright`` keeps an asyncio loop on this thread while the session
    is open, so Django would reject any sequential ORM call made in that
    window. The escape is restricted to the two tests below.
    """
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "1")


@pytest.mark.skipif(
    not _CHROMIUM_AVAILABLE,
    reason=(
        "local headless Chromium is required to run the production listing "
        "actions and the structural read over rendered DOM"
    ),
)
@pytest.mark.django_db
@pytest.mark.usefixtures("allow_sync_django_under_playwright")
class TestSourceConfirmationOnRenderedDom:
    """Real command, provider, actions and structural read over rendered DOM."""

    def test_confirms_a_pair_from_the_rendered_dom_and_persists_nothing(
        self, monkeypatch
    ) -> None:
        opened, closed, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        source = _install_rendered_source(
            monkeypatch,
            {
                patient.patient_source_key: _rendered_listing_document(
                    record=patient.patient_source_key,
                    paginator=_rendered_paginator(
                        page_links=("1",),
                        next_enabled=False,
                        current="Exibindo 1-1 de 1",
                    ),
                )
            },
        )
        _forbid_persistence_and_jobs(monkeypatch)
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        # Confirmation proves the whole chain: the rendered listing was read by
        # the production actions/JS, the real parser produced the single row,
        # the completeness classifier accepted it and the rendered cadastro
        # supplied the confirmed identity.
        assert "source confirmation: checked=1 confirmed=1 refused=0" in output
        assert "Nothing was persisted (source confirmation only)." in output
        assert _snapshot() == before

        handle = source.handles[0]
        assert handle.start_calls == 1
        assert handle.shutdown_calls == 1
        assert handle.rendered_listings == 1
        assert handle.rendered_page_links == 1
        assert handle.browser is not None
        assert handle.browser.is_connected() is False
        assert len(source.bridges) == 1
        assert source.bridges[0].bootstrap_calls == 1
        assert source.bridges[0].credentials == SYNTHETIC_CREDENTIALS

        # Aggregate output only: no record, name, rendered date or source key.
        assert CONFIRM_PATIENT not in output
        assert "PACIENTE SINTETICO" not in output
        assert _rendered_date(DAY) not in output
        assert _rendered_date(SOURCE_CLOSED_DATE) not in output
        assert "SYNTH-ADM-1" not in output
        assert opened.source_admission_key not in output
        assert closed.source_admission_key not in output

    def test_refuses_a_rendered_second_page_and_still_cleans_up(
        self, monkeypatch
    ) -> None:
        _, _, patient = _make_confirmable_pair(CONFIRM_PATIENT)
        source = _install_rendered_source(
            monkeypatch,
            {
                patient.patient_source_key: _rendered_listing_document(
                    record=patient.patient_source_key,
                    paginator=_rendered_paginator(
                        page_links=("1", "2"),
                        next_enabled=True,
                        current=None,
                    ),
                )
            },
        )
        _forbid_persistence_and_jobs(monkeypatch)
        before = _snapshot()

        output = _run("--confirm-source", "--limit", "1")

        # The refusal reason is produced by the real classifier from the
        # rendered paginator: only the DOM differs from the confirming case.
        assert "checked=1 confirmed=0 refused=1" in output
        assert "confirmation reason=source_capture_paginated count=1" in output
        assert _snapshot() == before

        handle = source.handles[0]
        assert handle.start_calls == 1
        assert handle.shutdown_calls == 1
        assert handle.rendered_listings == 1
        assert handle.rendered_page_links == 2
        assert handle.browser is not None
        assert handle.browser.is_connected() is False

        assert CONFIRM_PATIENT not in output
        assert "PACIENTE SINTETICO" not in output
        assert _rendered_date(DAY) not in output
        assert "SYNTH-ADM-1" not in output
