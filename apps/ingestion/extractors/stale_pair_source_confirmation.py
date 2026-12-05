"""One-shot, read-only source confirmation for stale-pair remediation (RSDP-S2).

Reads one patient's source admission history on a dedicated, exclusive
Playwright session and returns in-memory evidence only: the confirmed source
identity, the completeness of the listing, the normalized episodes and the
real instant the listing was observed.

Boundary (design D3/D4):

- It composes the operational session lifecycle
  (:class:`PlaywrightSessionHandle` with an ``ExclusiveBrowserProfile``, the
  canonical legacy login through :class:`RealHandleBridge` bootstrap and the
  legacy action helpers) instead of instantiating the ingestion worker
  command or calling its private methods.
- It never persists an admissions snapshot, never creates an ingestion run,
  never enqueues demographics/full-sync/summary work, never enriches ward or
  bed and never falls back to the Atendimentos listing: the patient history is
  the only source evidence read.
- One session serves one invocation (at most the bounded candidate set) and is
  shut down on success and on every error path. Login, reads and cleanup stay
  outside any clinical transaction.
- Completeness is structural, never ``len(rows)``: the whole rendered table
  must be considered, with no additional page, declared-total mismatch,
  parser-skipped admission row, truncated/virtual-scroll table or unexpected
  format. A listing with no paginator and no declared total has unproven
  coverage and is refused, never treated as a single page. Only then are
  episodes filtered by the pair's local date by the domain decision.

Failure taxonomy: a bootstrap/credential/session failure and an unusable
completeness-contract payload abort the invocation
(:class:`SourceConfirmationSessionError` /
:class:`SourceConfirmationContractError`); a per-candidate navigation or read
failure is a refusal (:class:`SourceConfirmationReadError`). Every message is
constant and sanitized: no patient record, source key, rendered date, raw
exception text, HTML, cookie or credential is ever included or chained.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.ingestion.extractors.browser_profile import ExclusiveBrowserProfile
from apps.ingestion.extractors.legacy_navigation import (
    AdmissionsListingProof,
    NavigationError,
    _remaining_ms,
    _remaining_ms_strict,
    build_demographics,
    click_internacoes,
    demographics_identity_matches,
    ensure_search_screen,
    normalize_patient_record,
    read_admissions_listing_proof,
    read_admissions_rows,
    search_patient,
    wait_for_admissions_table,
)
from apps.ingestion.extractors.legacy_session_bootstrap import (
    LegacyBootstrapError,
)
from apps.ingestion.extractors.playwright_session_handle import (
    PlaywrightSessionHandle,
)
from apps.ingestion.extractors.real_handle_bridge import RealHandleBridge
from apps.ingestion.historical_extraction import resolve_source_credentials
from apps.patients.stale_pair_remediation import (
    SOURCE_CAPTURE_EMPTY,
    SOURCE_CAPTURE_PAGINATED,
    SOURCE_FORMAT_UNEXPECTED,
    SOURCE_ROWS_SKIPPED,
    SOURCE_TABLE_TRUNCATED,
    SOURCE_TOTAL_MISMATCH,
    SourceAdmissionEpisode,
    SourceHistoryCapture,
)

logger = logging.getLogger(__name__)

EXCLUSIVE_PROFILE_LABEL = "stale-pair-confirmation"
"""Browser profile label reserved for this operation (never a worker label)."""

DEFAULT_READ_TIMEOUT_SECONDS = 180
"""Single monotonic budget (seconds) shared by one candidate read."""

LOGIN_TIMEOUT_SECONDS = 180
"""Same production-proven login timeout the persistent worker uses."""

TZ_SOURCE_MIRROR = ZoneInfo("America/Sao_Paulo")
"""Timezone the admissions mirror localizes naive snapshot datetimes to.

Date-only source cells are normalized to local midnight in this zone, which is
the instant ``upsert_admission_snapshot`` stores for a mirror-normalized
period (the admission-identity zone uses an identical UTC-3 offset).
"""

_SESSION_FAILURE_MESSAGE = "The stale-pair source confirmation session failed."
_READ_FAILURE_MESSAGE = (
    "The patient's source admission history could not be read."
)
_CONTRACT_FAILURE_MESSAGE = (
    "The source admission listing could not be proven complete."
)
_SHUTDOWN_FAILURE_MESSAGE = "Source confirmation teardown failed (sanitized)."


class SourceConfirmationAbortedError(Exception):
    """Systemic failure that aborts the whole confirmation invocation."""


class SourceConfirmationSessionError(SourceConfirmationAbortedError):
    """Bootstrap, credential or session failure (sanitized)."""


class SourceConfirmationContractError(SourceConfirmationAbortedError):
    """The completeness contract could not be evaluated (sanitized)."""


class SourceConfirmationReadError(Exception):
    """Per-candidate source read failure; the candidate is refused."""


def _utc_now() -> datetime:
    """Real instant of one observation (patched in tests)."""
    return timezone.now()


def _mirror_instant(value: date) -> datetime:
    """Normalize a source date-only cell to the mirror's local midnight."""
    return datetime.combine(value, datetime.min.time(), tzinfo=TZ_SOURCE_MIRROR)


def _classify_listing_completeness(
    proof: AdmissionsListingProof, *, parsed_rows: int
) -> str | None:
    """Return the constant refusal reason of a listing, or None if complete.

    The whole table must have been considered before any episode is filtered
    by date (design D3). ``parsed_rows`` is what the operational parser
    actually produced, so a rendered admission row the parser skipped
    invalidates the capture even when the rendered list looks unique.

    Completeness fails closed. The render body must belong to a recognized
    ``.ui-datatable`` root: a body without that structure is an unexpected
    format, never a complete listing. With a paginator, only the first/unique
    page is acceptable: the active page index must be a known ``0``, there
    must be exactly one page link and the next control must be present and
    explicitly disabled. Without a paginator, the rendered rows are proven to
    be the whole listing only by a declared total that matches them; no
    paginator and no trustworthy total is unproven coverage, never an implicit
    single page.
    """
    if not proof.table_found or not proof.root_recognized:
        return SOURCE_FORMAT_UNEXPECTED
    if proof.virtual_scroll:
        return SOURCE_TABLE_TRUNCATED
    if proof.admission_rows == 0:
        if proof.empty_message or proof.unsupported_rows == 0:
            return SOURCE_CAPTURE_EMPTY
        return SOURCE_FORMAT_UNEXPECTED
    if proof.unsupported_rows:
        return SOURCE_FORMAT_UNEXPECTED
    if parsed_rows != proof.admission_rows:
        return SOURCE_ROWS_SKIPPED
    if proof.paginator_present and (
        proof.paginator_page_index != 0
        or proof.paginator_page_links != 1
        or not proof.paginator_next_present
        or proof.paginator_next_enabled
    ):
        return SOURCE_CAPTURE_PAGINATED
    declared_totals = {
        total
        for total in (proof.paginator_total, proof.configured_total)
        if total is not None
    }
    if not declared_totals and not proof.paginator_present:
        return SOURCE_CAPTURE_PAGINATED
    if any(total != parsed_rows for total in declared_totals):
        return SOURCE_TOTAL_MISMATCH
    return None


class StalePairSourceReader:
    """Read-only patient-history reader bound to one authenticated session.

    Args:
        handle: Session handle used only to detect a lost session.
        page: The already-open root page of the one-shot session.
        clock: Callable returning the real observation instant.
        timeout: Single monotonic budget (seconds) shared by every action of
            one candidate read.
    """

    def __init__(
        self,
        *,
        handle: Any,
        page: Any,
        clock: Callable[[], datetime] | None = None,
        timeout: int = DEFAULT_READ_TIMEOUT_SECONDS,
    ) -> None:
        self._handle = handle
        self._page = page
        self._clock = clock
        self._timeout = timeout

    def _captured_at(self) -> datetime:
        clock = self._clock if self._clock is not None else _utc_now
        return clock()

    def read_patient_history(self, *, patient_record: str) -> SourceHistoryCapture:
        """Read one patient's complete admission history into memory.

        Args:
            patient_record: Source patient record of the planned pair.

        Returns:
            The in-memory capture (identity, completeness, episodes and the
            real observation instant). Nothing is persisted.

        Raises:
            SourceConfirmationReadError: This candidate could not be read; it
                is refused and the invocation may continue.
            SourceConfirmationSessionError: The session or its identity
                boundary is unusable; the invocation must abort.
            SourceConfirmationContractError: The completeness contract could
                not be evaluated; the invocation must abort.
        """
        if self._timeout <= 0:
            raise SourceConfirmationReadError(_READ_FAILURE_MESSAGE)
        record = normalize_patient_record(patient_record or "")
        if not record.strip():
            raise SourceConfirmationReadError(_READ_FAILURE_MESSAGE)

        deadline_s = time.monotonic() + self._timeout
        self._navigate_to_listing(record, deadline_s)

        proof = self._read_listing_proof()
        parsed_rows = self._read_listing_rows()
        captured_at = self._captured_at()
        incomplete_reason = _classify_listing_completeness(
            proof, parsed_rows=len(parsed_rows)
        )
        identity_confirmed = self._read_identity(record, deadline_s)

        return SourceHistoryCapture(
            identity_confirmed=identity_confirmed,
            episodes=tuple(_episode_from_row(row) for row in parsed_rows),
            captured_at=captured_at,
            incomplete_reason=incomplete_reason,
        )

    def _navigate_to_listing(self, record: str, deadline_s: float) -> None:
        """Run the canonical search -> admissions action sequence."""
        try:
            ensure_search_screen(self._page, timeout_ms=_remaining_ms(deadline_s))
            search_patient(
                self._page,
                patient_record=record,
                timeout_ms=_remaining_ms(deadline_s),
            )
            click_internacoes(self._page, timeout_ms=_remaining_ms(deadline_s))
            wait_for_admissions_table(
                self._page, timeout_ms=_remaining_ms_strict(deadline_s)
            )
        except NavigationError:
            self._raise_read_failure()
        except Exception:
            # Unexpected failures are sanitized too: no raw chain may reach
            # the command, its output or its logs.
            self._raise_read_failure()

    def _read_listing_proof(self) -> AdmissionsListingProof:
        """Read the structural listing evidence (systemic when unusable)."""
        try:
            return read_admissions_listing_proof(self._page)
        except Exception:
            raise SourceConfirmationContractError(_CONTRACT_FAILURE_MESSAGE) from None

    def _read_listing_rows(self) -> list[dict[str, Any]]:
        """Read the admission rows with the operational parser."""
        try:
            return read_admissions_rows(self._page)
        except Exception:
            raise SourceConfirmationContractError(_CONTRACT_FAILURE_MESSAGE) from None

    def _read_identity(self, record: str, deadline_s: float) -> bool:
        """Confirm the source identity through the demographics contract."""
        try:
            demographics = build_demographics(
                self._page, timeout_ms=_remaining_ms(deadline_s)
            )
        except Exception:
            self._raise_read_failure()
        return demographics_identity_matches(
            requested_patient_record=record, demographics=demographics
        )

    def _raise_read_failure(self) -> NoReturn:
        """Raise the sanitized refusal, or abort when the session is lost."""
        connected = False
        try:
            connected = bool(self._handle.is_connected())
        except Exception:
            connected = False
        if not connected:
            raise SourceConfirmationSessionError(_SESSION_FAILURE_MESSAGE) from None
        raise SourceConfirmationReadError(_READ_FAILURE_MESSAGE) from None


def _episode_from_row(row: dict[str, Any]) -> SourceAdmissionEpisode:
    """Normalize one parsed admission row by the mirror period contract.

    The operational parser contract guarantees ``date`` values; anything else
    is an unusable completeness payload and aborts the invocation.
    """
    starts_at = row.get("admissionStart")
    ends_at = row.get("admissionEnd")
    if not isinstance(starts_at, date):
        raise SourceConfirmationContractError(_CONTRACT_FAILURE_MESSAGE)
    if ends_at is not None and not isinstance(ends_at, date):
        raise SourceConfirmationContractError(_CONTRACT_FAILURE_MESSAGE)
    return SourceAdmissionEpisode(
        starts_at=_mirror_instant(starts_at),
        ends_at=_mirror_instant(ends_at) if ends_at is not None else None,
    )


class StalePairSourceConfirmationProvider:
    """Owns one exclusive, authenticated source session per invocation.

    Args:
        headless: Whether Chromium runs headless (same default as the worker).
        timeout: Per-candidate read budget in seconds.
        login_timeout: Legacy login timeout in seconds.
        clock: Callable returning the real observation instant.
    """

    def __init__(
        self,
        *,
        headless: bool = True,
        timeout: int = DEFAULT_READ_TIMEOUT_SECONDS,
        login_timeout: int = LOGIN_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._headless = headless
        self._timeout = timeout
        self._login_timeout = login_timeout
        self._clock = clock

    @contextmanager
    def open(self) -> Iterator[StalePairSourceReader]:
        """Open the one-shot session, yield one reader and always clean up."""
        profile = ExclusiveBrowserProfile(label=EXCLUSIVE_PROFILE_LABEL)
        handle = PlaywrightSessionHandle(profile=profile, headless=self._headless)
        try:
            self._start_authenticated_session(handle)
            yield StalePairSourceReader(
                handle=handle,
                page=self._require_page(handle),
                clock=self._clock,
                timeout=self._timeout,
            )
        finally:
            self._shutdown(handle)

    def _start_authenticated_session(self, handle: Any) -> None:
        """Start the browser and bootstrap the authenticated legacy session.

        Every failure before the caller receives the reader is systemic and
        sanitized; credentials are held in memory by the bridge only.
        """
        try:
            handle.start()
            credentials = resolve_source_credentials()
            bridge = RealHandleBridge(
                handle,
                credentials=credentials,
                login_timeout=self._login_timeout,
            )
            bridge.bootstrap()
        except (LegacyBootstrapError, ValueError, NavigationError):
            raise SourceConfirmationSessionError(_SESSION_FAILURE_MESSAGE) from None
        except Exception:
            raise SourceConfirmationSessionError(_SESSION_FAILURE_MESSAGE) from None

    @staticmethod
    def _require_page(handle: Any) -> Any:
        """Return the session page or abort; a page-less session is unusable."""
        try:
            page = handle.ensure_current_page()
        except Exception:
            page = None
        if page is None:
            raise SourceConfirmationSessionError(_SESSION_FAILURE_MESSAGE)
        return page

    @staticmethod
    def _shutdown(handle: Any) -> None:
        """Best-effort teardown; never masks the primary outcome."""
        try:
            handle.shutdown()
        except Exception:
            logger.warning(_SHUTDOWN_FAILURE_MESSAGE)
