"""One-shot source confirmation provider for stale pairs (RSDP-S2, R1/R2/R5).

The provider composes the operational Playwright session lifecycle
(``PlaywrightSessionHandle`` + exclusive profile + bridge bootstrap) with the
operational legacy action helpers and a structural read of the admissions
listing. Everything is synthetic: a fake ``frame_pol`` supplies the rendered
rows, the pagination/total evidence and the demographics payload, so no
browser, login, portal or patient data is involved.

What this module proves:

- R1: exclusive profile, bootstrap, cleanup on success **and** on every error
  path, and no source action at all when the candidate cannot be read.
- R2: completeness is structural (the whole table must be considered) and
  precedes any episode decision; partial/paginated/divergent/skipped/
  truncated/unexpected listings never yield a complete capture, and identity
  is confirmed from the source-bounded demographics contract.
- R5: systemic bootstrap/session/completeness-contract failures abort the
  invocation with constant sanitized messages, while per-candidate read
  failures stay refusals with no raw text, no record number and no chaining.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from apps.ingestion.extractors import stale_pair_source_confirmation as provider_module
from apps.ingestion.extractors.legacy_navigation import (
    _LISTING_STRUCTURE_JS,
    DEMOGRAPHIC_FIELD_SELECTORS,
    SEL_CADASTRO_TAB,
    SEL_DADOS_DO_PACIENTE,
    SEL_INTERNACOES_TABLE_ROWS,
    SEL_PRONTUARIO_INPUT,
    AdmissionsListingProof,
    NavigationError,
    NavigationTimeoutError,
)
from apps.ingestion.extractors.legacy_session_bootstrap import LegacyBootstrapError
from apps.ingestion.extractors.stale_pair_source_confirmation import (
    DEFAULT_READ_TIMEOUT_SECONDS,
    EXCLUSIVE_PROFILE_LABEL,
    SourceConfirmationContractError,
    SourceConfirmationReadError,
    SourceConfirmationSessionError,
    StalePairSourceConfirmationProvider,
    StalePairSourceReader,
    _classify_listing_completeness,
)
from apps.patients.stale_pair_remediation import (
    SOURCE_CAPTURE_EMPTY,
    SOURCE_CAPTURE_PAGINATED,
    SOURCE_FORMAT_UNEXPECTED,
    SOURCE_ROWS_SKIPPED,
    SOURCE_TABLE_TRUNCATED,
    SOURCE_TOTAL_MISMATCH,
    SourceAdmissionEpisode,
)
from tests.unit.test_legacy_navigation import (
    FakeNavigationFrame,
    FakeNavigationPage,
)

TZ_LOCAL = ZoneInfo("America/Bahia")
PATIENT_RECORD = "14160147"
OTHER_RECORD = "14160148"
SENTINEL = "SENTINELA-PRIVADA-DO-FONTE"
CAPTURED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=TZ_LOCAL)
LOCAL_START = datetime(2026, 5, 1, 0, 0, tzinfo=TZ_LOCAL)
LOCAL_END = datetime(2026, 5, 3, 0, 0, tzinfo=TZ_LOCAL)


# ---------------------------------------------------------------------------
# Synthetic listing evidence
# ---------------------------------------------------------------------------


def proof_payload(**overrides: Any) -> dict[str, Any]:
    """Raw ``_LISTING_STRUCTURE_JS`` payload of one complete listing.

    Completeness fails closed: without a paginator the listing needs a
    declared total equal to the rendered rows, so the default carries
    ``configuredTotal=1`` for its single synthetic admission row.
    """
    payload: dict[str, Any] = {
        "tableFound": True,
        "rootRecognized": True,
        "admissionRows": 1,
        "unsupportedRows": 0,
        "emptyMessage": False,
        "paginatorPresent": False,
        "paginatorPageLinks": 0,
        "paginatorPageIndex": None,
        "paginatorNextPresent": False,
        "paginatorNextEnabled": False,
        "paginatorTotal": None,
        "configuredTotal": 1,
        "virtualScroll": False,
    }
    payload.update(overrides)
    return payload


def listing_proof(**overrides: Any) -> AdmissionsListingProof:
    """Parsed evidence equivalent of :func:`proof_payload`."""
    payload = proof_payload(**overrides)
    return AdmissionsListingProof(
        table_found=bool(payload["tableFound"]),
        root_recognized=bool(payload["rootRecognized"]),
        admission_rows=int(payload["admissionRows"]),
        unsupported_rows=int(payload["unsupportedRows"]),
        empty_message=bool(payload["emptyMessage"]),
        paginator_present=bool(payload["paginatorPresent"]),
        paginator_page_links=int(payload["paginatorPageLinks"]),
        paginator_page_index=payload["paginatorPageIndex"],
        paginator_next_present=bool(payload["paginatorNextPresent"]),
        paginator_next_enabled=bool(payload["paginatorNextEnabled"]),
        paginator_total=payload["paginatorTotal"],
        configured_total=payload["configuredTotal"],
        virtual_scroll=bool(payload["virtualScroll"]),
    )


def admission_row(
    *,
    start: str = "01/05/2026",
    end: str = "03/05/2026",
    key: str = "SYNTH-ADM-1",
) -> dict[str, Any]:
    """One rendered admission row as ``read_admissions_rows`` sees it."""
    return {
        "dataRi": "0",
        "dataRk": key,
        "cells": [start, end, "SETOR SINTETICO", "LEITO 1", "Detalhes"],
        "hasDetailsLink": True,
    }


def demographics_payload(record: str = PATIENT_RECORD) -> dict[str, str]:
    return {"prontuario": record, "nome": "PACIENTE SINTETICO", "cpf": ""}


@dataclass(frozen=True)
class SyntheticReading:
    """One complete source read: rendered rows, listing proof and identity."""

    rows: tuple[dict[str, Any], ...] = (admission_row(),)
    proof: Mapping[str, Any] = field(default_factory=proof_payload)
    demographics: Mapping[str, str] = field(default_factory=demographics_payload)
    navigation_error: Exception | None = None


class ScriptedSourcePage(FakeNavigationPage):
    """Search-screen host that raises one scripted failure per reading."""

    def __init__(self, readings: Sequence[SyntheticReading]) -> None:
        super().__init__()
        self._readings = list(readings)
        self.reads_started = 0

    def locator(self, selector: str, has_text: Any = None) -> Any:
        if selector == SEL_PRONTUARIO_INPUT:
            self.reads_started += 1
            if self._readings and self._readings[0].navigation_error is not None:
                raise self._readings[0].navigation_error
        return super().locator(selector, has_text)


class ScriptedSourceFrame(FakeNavigationFrame):
    """``frame_pol`` double serving one synthetic reading per source query."""

    def __init__(self, readings: Sequence[SyntheticReading]) -> None:
        super().__init__()
        self._readings = list(readings)
        self._active: SyntheticReading | None = None
        self.listing_reads = 0

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression == _LISTING_STRUCTURE_JS:
            if not self._readings:
                raise AssertionError("unexpected additional source read")
            self._active = self._readings.pop(0)
            self.listing_reads += 1
            payload = self._active.proof
            return payload if not isinstance(payload, dict) else dict(payload)
        if self._active is not None:
            return dict(self._active.demographics)
        return super().evaluate(expression, arg)

    def eval_on_selector_all(
        self, selector: str, expression: str
    ) -> list[dict[str, Any]]:
        if selector == SEL_INTERNACOES_TABLE_ROWS and self._active is not None:
            return [dict(row) for row in self._active.rows]
        return super().eval_on_selector_all(selector, expression)


def scripted_page(
    readings: Sequence[SyntheticReading],
) -> tuple[ScriptedSourcePage, ScriptedSourceFrame]:
    """Build a search screen + ``frame_pol`` wired for scripted readings."""
    page = ScriptedSourcePage(readings)
    for selector in (
        SEL_PRONTUARIO_INPUT,
        "role:link:Pesquisa Avançada",
        "text:Internações",
        SEL_DADOS_DO_PACIENTE,
    ):
        page.make_selector_visible(selector)
    frame = ScriptedSourceFrame(readings)
    frame.make_selector_visible(SEL_CADASTRO_TAB)
    frame.make_selector_visible(DEMOGRAPHIC_FIELD_SELECTORS["prontuario"])
    page.set_frame(frame)
    return page, frame


class FakeSourceHandle:
    """Fake ``PlaywrightSessionHandle`` with lifecycle instrumentation."""

    def __init__(self, page: Any, *, connected: bool = True) -> None:
        self.page = page
        self.connected = connected
        self.start_calls = 0
        self.shutdown_calls = 0
        self.profile: Any = None
        self.headless: bool | None = None
        self.start_error: Exception | None = None

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def ensure_current_page(self) -> Any:
        return self.page

    def is_connected(self) -> bool:
        return self.connected

    def get_page_html(self) -> str:
        return ""


class FakeBridge:
    """Fake ``RealHandleBridge`` exposing only the bootstrap boundary."""

    instances: list["FakeBridge"] = []
    bootstrap_error: Exception | None = None

    def __init__(
        self, handle: Any, *, credentials: Any = None, login_timeout: int = 60
    ) -> None:
        self.handle = handle
        self.credentials = credentials
        self.login_timeout = login_timeout
        self.bootstrap_calls = 0
        FakeBridge.instances.append(self)

    def bootstrap(self) -> None:
        self.bootstrap_calls += 1
        if FakeBridge.bootstrap_error is not None:
            raise FakeBridge.bootstrap_error


def install_session(
    monkeypatch: pytest.MonkeyPatch,
    page: Any,
    *,
    connected: bool = True,
    start_error: Exception | None = None,
    credentials_error: Exception | None = None,
    bootstrap_error: Exception | None = None,
) -> dict[str, Any]:
    """Patch the provider's session wiring with synthetic doubles."""
    created: dict[str, Any] = {}
    FakeBridge.instances = []
    FakeBridge.bootstrap_error = bootstrap_error

    def _handle_factory(*, profile: Any = None, headless: bool = True) -> FakeSourceHandle:
        handle = FakeSourceHandle(page, connected=connected)
        handle.start_error = start_error
        handle.profile = profile
        handle.headless = headless
        created["handle"] = handle
        return handle

    def _credentials() -> Any:
        if credentials_error is not None:
            raise credentials_error
        return object()

    monkeypatch.setattr(provider_module, "PlaywrightSessionHandle", _handle_factory)
    monkeypatch.setattr(provider_module, "RealHandleBridge", FakeBridge)
    monkeypatch.setattr(provider_module, "resolve_source_credentials", _credentials)
    return created


def reader_for(
    page: FakeNavigationPage,
    *,
    connected: bool = True,
    clock: Any = None,
) -> StalePairSourceReader:
    handle = FakeSourceHandle(page, connected=connected)
    return StalePairSourceReader(
        handle=handle,
        page=page,
        clock=clock or (lambda: CAPTURED_AT),
    )


def provider(clock: Any = None) -> StalePairSourceConfirmationProvider:
    return StalePairSourceConfirmationProvider(clock=clock or (lambda: CAPTURED_AT))


# ---------------------------------------------------------------------------
# R2 - completeness before uniqueness
# ---------------------------------------------------------------------------


class TestCompleteListing:
    def test_complete_listing_normalizes_the_episode_per_mirror_contract(
        self,
    ) -> None:
        page, frame = scripted_page([SyntheticReading()])

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.complete
        assert capture.identity_confirmed
        assert capture.captured_at == CAPTURED_AT
        assert capture.episodes == (
            SourceAdmissionEpisode(starts_at=LOCAL_START, ends_at=LOCAL_END),
        )
        assert frame.listing_reads == 1

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            (
                {
                    "paginatorPresent": True,
                    "paginatorPageLinks": 2,
                    "paginatorPageIndex": 0,
                    "paginatorNextEnabled": True,
                },
                SOURCE_CAPTURE_PAGINATED,
            ),
            (
                {"paginatorPresent": True, "paginatorPageIndex": None},
                SOURCE_CAPTURE_PAGINATED,
            ),
            (
                {
                    "paginatorPresent": True,
                    "paginatorPageLinks": 1,
                    "paginatorPageIndex": 0,
                    "paginatorNextEnabled": True,
                },
                SOURCE_CAPTURE_PAGINATED,
            ),
            # Fail-closed: a paginator without a next control has no proof that
            # the first page is also the last one; absence is not "disabled".
            (
                {
                    "paginatorPresent": True,
                    "paginatorPageLinks": 1,
                    "paginatorPageIndex": 0,
                    "paginatorNextPresent": False,
                    "paginatorNextEnabled": False,
                    "paginatorTotal": 1,
                    "configuredTotal": None,
                },
                SOURCE_CAPTURE_PAGINATED,
            ),
            # Fail-closed: a single link with a disabled next control is not a
            # proof of the first page; the active page index must be zero.
            (
                {
                    "paginatorPresent": True,
                    "paginatorPageLinks": 1,
                    "paginatorPageIndex": 2,
                    "paginatorNextEnabled": False,
                },
                SOURCE_CAPTURE_PAGINATED,
            ),
            # Fail-closed: no paginator and no declared total is unproven
            # coverage, never an implicit complete listing.
            (
                {
                    "paginatorPresent": False,
                    "paginatorTotal": None,
                    "configuredTotal": None,
                },
                SOURCE_CAPTURE_PAGINATED,
            ),
            ({"configuredTotal": 5}, SOURCE_TOTAL_MISMATCH),
            ({"paginatorTotal": 3}, SOURCE_TOTAL_MISMATCH),
            # Fail-closed: a body without a recognized .ui-datatable root is an
            # unexpected structure, even when the widget total coincides.
            ({"rootRecognized": False}, SOURCE_FORMAT_UNEXPECTED),
            ({"admissionRows": 2}, SOURCE_ROWS_SKIPPED),
            ({"unsupportedRows": 1}, SOURCE_FORMAT_UNEXPECTED),
            ({"tableFound": False}, SOURCE_FORMAT_UNEXPECTED),
            ({"virtualScroll": True}, SOURCE_TABLE_TRUNCATED),
        ],
    )
    def test_structural_incompleteness_is_refused(
        self, overrides: dict[str, Any], reason: str
    ) -> None:
        page, _ = scripted_page([SyntheticReading(proof=proof_payload(**overrides))])

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.incomplete_reason == reason
        assert not capture.complete

    def test_single_page_paginator_proves_the_whole_listing(self) -> None:
        page, _ = scripted_page(
            [
                SyntheticReading(
                    proof=proof_payload(
                        paginatorPresent=True,
                        paginatorPageLinks=1,
                        paginatorPageIndex=0,
                        paginatorNextPresent=True,
                        paginatorNextEnabled=False,
                        paginatorTotal=1,
                        configuredTotal=None,
                    )
                )
            ]
        )

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.complete

    def test_empty_listing_is_refused(self) -> None:
        page, _ = scripted_page(
            [
                SyntheticReading(
                    rows=(),
                    proof=proof_payload(admissionRows=0, emptyMessage=True),
                )
            ]
        )

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.incomplete_reason == SOURCE_CAPTURE_EMPTY

    def test_unrecognized_empty_notice_is_an_unexpected_format(self) -> None:
        page, _ = scripted_page(
            [
                SyntheticReading(
                    rows=(),
                    proof=proof_payload(
                        admissionRows=0, unsupportedRows=1, emptyMessage=False
                    ),
                )
            ]
        )

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.incomplete_reason == SOURCE_FORMAT_UNEXPECTED

    def test_completeness_classification_ignores_the_row_list_length(self) -> None:
        assert (
            _classify_listing_completeness(
                listing_proof(admissionRows=0, emptyMessage=True), parsed_rows=0
            )
            == SOURCE_CAPTURE_EMPTY
        )
        assert (
            _classify_listing_completeness(
                listing_proof(admissionRows=4), parsed_rows=1
            )
            == SOURCE_ROWS_SKIPPED
        )
        assert _classify_listing_completeness(listing_proof(), parsed_rows=1) is None


class TestSourceIdentity:
    def test_divergent_source_patient_is_not_confirmed(self) -> None:
        page, _ = scripted_page(
            [SyntheticReading(demographics=demographics_payload(OTHER_RECORD))]
        )

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.complete
        assert not capture.identity_confirmed

    def test_empty_source_identity_is_not_confirmed(self) -> None:
        page, _ = scripted_page([SyntheticReading(demographics={"prontuario": ""})])

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert not capture.identity_confirmed


# ---------------------------------------------------------------------------
# R5 - sanitized per-candidate failures vs systemic aborts
# ---------------------------------------------------------------------------


class TestFailureTaxonomy:
    def test_source_read_error_is_per_candidate_and_sanitized(self) -> None:
        page, _ = scripted_page(
            [SyntheticReading(navigation_error=NavigationTimeoutError(SENTINEL))]
        )

        with pytest.raises(SourceConfirmationReadError) as excinfo:
            reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert SENTINEL not in str(excinfo.value)
        assert SENTINEL not in repr(excinfo.value)
        assert PATIENT_RECORD not in str(excinfo.value)
        assert excinfo.value.__cause__ is None

    def test_unexpected_candidate_exception_is_sanitized(self) -> None:
        page, _ = scripted_page(
            [SyntheticReading(navigation_error=RuntimeError(SENTINEL))]
        )

        with pytest.raises(SourceConfirmationReadError) as excinfo:
            reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert SENTINEL not in str(excinfo.value)
        assert excinfo.value.__cause__ is None

    def test_lost_session_aborts_instead_of_refusing_one_candidate(self) -> None:
        page, _ = scripted_page(
            [SyntheticReading(navigation_error=NavigationError(SENTINEL))]
        )

        with pytest.raises(SourceConfirmationSessionError):
            reader_for(page, connected=False).read_patient_history(
                patient_record=PATIENT_RECORD
            )

    def test_unusable_structural_payload_aborts_the_invocation(self) -> None:
        page, frame = scripted_page([SyntheticReading()])
        frame.evaluate = lambda expression, arg=None: None  # type: ignore[method-assign]

        with pytest.raises(SourceConfirmationContractError):
            reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

    def test_empty_patient_record_is_refused_without_touching_the_page(self) -> None:
        page, _ = scripted_page([SyntheticReading()])

        with pytest.raises(SourceConfirmationReadError):
            reader_for(page).read_patient_history(patient_record="   ")

        assert page.reads_started == 0


# ---------------------------------------------------------------------------
# R1 - one-shot session lifecycle
# ---------------------------------------------------------------------------


class TestSessionLifecycle:
    def test_exclusive_profile_bootstraps_once_and_cleans_up(self, monkeypatch) -> None:
        page, _ = scripted_page([SyntheticReading()])
        created = install_session(monkeypatch, page)

        with provider().open() as reader:
            capture = reader.read_patient_history(patient_record=PATIENT_RECORD)

        handle = created["handle"]
        assert capture.complete
        assert handle.profile.label == EXCLUSIVE_PROFILE_LABEL
        assert handle.start_calls == 1
        assert handle.shutdown_calls == 1
        assert len(FakeBridge.instances) == 1
        assert FakeBridge.instances[0].bootstrap_calls == 1

    def test_bootstrap_failure_aborts_and_still_cleans_up(self, monkeypatch) -> None:
        page, _ = scripted_page([SyntheticReading()])
        created = install_session(
            monkeypatch, page, bootstrap_error=LegacyBootstrapError(SENTINEL)
        )

        with pytest.raises(SourceConfirmationSessionError) as excinfo:
            with provider().open():
                pytest.fail("the provider must not yield a reader")

        assert SENTINEL not in str(excinfo.value)
        assert created["handle"].shutdown_calls == 1

    def test_missing_credentials_abort_before_bootstrap(self, monkeypatch) -> None:
        page, _ = scripted_page([SyntheticReading()])
        created = install_session(
            monkeypatch, page, credentials_error=ValueError(SENTINEL)
        )

        with pytest.raises(SourceConfirmationSessionError) as excinfo:
            with provider().open():
                pytest.fail("the provider must not yield a reader")

        assert SENTINEL not in str(excinfo.value)
        assert created["handle"].shutdown_calls == 1

    def test_start_failure_aborts_and_cleans_up(self, monkeypatch) -> None:
        page, _ = scripted_page([SyntheticReading()])
        created = install_session(monkeypatch, page, start_error=RuntimeError(SENTINEL))

        with pytest.raises(SourceConfirmationSessionError) as excinfo:
            with provider().open():
                pytest.fail("the provider must not yield a reader")

        assert SENTINEL not in str(excinfo.value)
        assert created["handle"].shutdown_calls == 1

    def test_missing_page_aborts_and_cleans_up(self, monkeypatch) -> None:
        created = install_session(monkeypatch, None)

        with pytest.raises(SourceConfirmationSessionError):
            with provider().open():
                pytest.fail("the provider must not yield a reader")

        assert created["handle"].shutdown_calls == 1

    def test_caller_errors_are_not_converted_into_session_failures(
        self, monkeypatch
    ) -> None:
        page, _ = scripted_page([SyntheticReading()])
        install_session(monkeypatch, page)

        with pytest.raises(ValueError):
            with provider().open():
                raise ValueError(SENTINEL)

    def test_cleanup_failure_never_masks_the_capture(self, monkeypatch) -> None:
        page, _ = scripted_page([SyntheticReading()])
        created = install_session(monkeypatch, page)

        with provider().open() as reader:
            original_shutdown = created["handle"].shutdown

            def _explode() -> None:
                original_shutdown()
                raise RuntimeError(SENTINEL)

            created["handle"].shutdown = _explode
            capture = reader.read_patient_history(patient_record=PATIENT_RECORD)

        assert capture.complete
        assert created["handle"].shutdown_calls == 1

    def test_the_reader_reuses_one_bootstrap_for_several_candidates(
        self, monkeypatch
    ) -> None:
        readings = [
            SyntheticReading(demographics=demographics_payload(PATIENT_RECORD)),
            SyntheticReading(demographics=demographics_payload(PATIENT_RECORD)),
        ]
        page, frame = scripted_page(readings)
        install_session(monkeypatch, page)

        with provider().open() as reader:
            first = reader.read_patient_history(patient_record=PATIENT_RECORD)
            second = reader.read_patient_history(patient_record=OTHER_RECORD)

        assert first.identity_confirmed
        assert not second.identity_confirmed
        assert len(FakeBridge.instances) == 1
        assert FakeBridge.instances[0].bootstrap_calls == 1
        assert frame.listing_reads == 2


class TestTimeoutBudget:
    def test_shared_deadline_bounds_every_action(self) -> None:
        page, _ = scripted_page([SyntheticReading()])

        reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert page.wait_timeouts
        assert all(
            timeout <= DEFAULT_READ_TIMEOUT_SECONDS * 1000
            for timeout in page.wait_timeouts
        )

    def test_zero_budget_is_refused_before_any_action(self) -> None:
        page, _ = scripted_page([SyntheticReading()])
        reader = StalePairSourceReader(
            handle=FakeSourceHandle(page), page=page, timeout=0
        )

        with pytest.raises(SourceConfirmationReadError):
            reader.read_patient_history(patient_record=PATIENT_RECORD)

        assert page.reads_started == 0


class TestNoClinicalSideEffects:
    def test_provider_module_owns_no_writer_run_or_job_entry_point(self) -> None:
        for forbidden in (
            "persist_admissions_snapshot",
            "queue_admissions_only_run",
            "queue_demographics_only_run",
            "enqueue_most_recent_admission_full_sync",
            "IngestionRun",
            "Admission",
            "Patient",
            # No Atendimentos fallback and no ward/bed enrichment path.
            "click_atendimentos",
            "wait_for_encounters_table",
            "read_encounter_dates",
            "backfill_admission_ward_from_census",
        ):
            assert not hasattr(provider_module, forbidden)

    def test_capture_keeps_normalized_immutable_episodes(self) -> None:
        page, _ = scripted_page([SyntheticReading()])

        capture = reader_for(page).read_patient_history(patient_record=PATIENT_RECORD)

        assert isinstance(capture.episodes, tuple)
        assert capture.episodes[0].starts_at == LOCAL_START
