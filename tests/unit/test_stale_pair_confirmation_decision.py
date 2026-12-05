"""Pure source-confirmation decision for simple stale pairs (RSDP-S2, R3/R4).

Covers design D3 as a pure contract: only one complete, freshly captured
source read with a confirmed identity authorizes a simple pair whose single
episode on the local admission date has explicit, exactly matching normalized
start and end. Zero/multiple episodes, open episodes, divergent or
insufficiently precise periods, expired/future/pre-inspection captures,
partial listings and unconfirmed identities are refused with a constant
sanitized reason; no hour is invented and no previous inspection is reused.

Nothing here touches the database, Playwright or the source system.
"""

from __future__ import annotations

import dataclasses
import inspect
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.patients.stale_pair_remediation import (
    CAPTURE_BEFORE_INSPECTION,
    CAPTURE_EXPIRED,
    CAPTURE_FROM_FUTURE,
    CONFIRMATION_CONFIRMED,
    CONFIRMATION_TTL,
    EPISODE_AMBIGUOUS,
    EPISODE_NOT_FOUND,
    EPISODE_OPEN,
    PERIOD_MISMATCH,
    SOURCE_CAPTURE_EMPTY,
    SOURCE_CAPTURE_PAGINATED,
    SOURCE_FORMAT_UNEXPECTED,
    SOURCE_IDENTITY_UNCONFIRMED,
    SOURCE_ROWS_SKIPPED,
    SOURCE_TABLE_TRUNCATED,
    SOURCE_TOTAL_MISMATCH,
    STALE_PAIR_SOURCE_LOCK_KEY,
    SourceAdmissionEpisode,
    SourceHistoryCapture,
    StalePairPeriod,
    decide_pair_confirmation,
)

TZ_LOCAL = ZoneInfo("America/Bahia")
LOCAL_DATE = date(2026, 5, 1)


def _local(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


PAIR_START = _local("2026-05-01T00:00:00")
PAIR_END = _local("2026-05-03T00:00:00")
INSPECTED_AT = _local("2026-06-01T12:00:00")
NOW = INSPECTED_AT

STRUCTURAL_REFUSALS = (
    SOURCE_CAPTURE_EMPTY,
    SOURCE_CAPTURE_PAGINATED,
    SOURCE_TOTAL_MISMATCH,
    SOURCE_ROWS_SKIPPED,
    SOURCE_TABLE_TRUNCATED,
    SOURCE_FORMAT_UNEXPECTED,
)


def _period(
    *,
    local_date: date = LOCAL_DATE,
    start: datetime = PAIR_START,
    end: datetime = PAIR_END,
) -> StalePairPeriod:
    return StalePairPeriod(
        local_admission_date=local_date,
        admission_start=start,
        discharge_end=end,
    )


def _episode(
    *,
    start: datetime = PAIR_START,
    end: datetime | None = PAIR_END,
) -> SourceAdmissionEpisode:
    return SourceAdmissionEpisode(starts_at=start, ends_at=end)


def _capture(
    *,
    episodes: tuple[SourceAdmissionEpisode, ...] = (),
    captured_at: datetime = INSPECTED_AT,
    identity_confirmed: bool = True,
    incomplete_reason: str | None = None,
) -> SourceHistoryCapture:
    return SourceHistoryCapture(
        identity_confirmed=identity_confirmed,
        episodes=episodes,
        captured_at=captured_at,
        incomplete_reason=incomplete_reason,
    )


def _decide(
    capture: SourceHistoryCapture,
    *,
    period: StalePairPeriod | None = None,
    inspected_at: datetime = INSPECTED_AT,
    now: datetime = NOW,
) -> str:
    return decide_pair_confirmation(
        period=period or _period(),
        capture=capture,
        inspected_at=inspected_at,
        now=now,
    )


class TestConfirmedPair:
    def test_one_compatible_closed_episode_confirms_the_pair(self) -> None:
        capture = _capture(episodes=(_episode(),))

        assert _decide(capture) == CONFIRMATION_CONFIRMED

    def test_episodes_from_other_dates_do_not_interfere(self) -> None:
        other = _local("2026-04-10T00:00:00")
        capture = _capture(
            episodes=(
                _episode(start=other, end=_local("2026-04-12T00:00:00")),
                _episode(),
            )
        )

        assert _decide(capture) == CONFIRMATION_CONFIRMED

    def test_capture_at_the_ten_minute_boundary_is_still_fresh(self) -> None:
        captured_at = NOW - CONFIRMATION_TTL
        capture = _capture(episodes=(_episode(),), captured_at=captured_at)

        assert (
            _decide(capture, inspected_at=captured_at) == CONFIRMATION_CONFIRMED
        )


class TestEpisodeUniqueness:
    def test_no_episode_on_the_local_date_is_refused(self) -> None:
        other = _local("2026-04-10T00:00:00")
        capture = _capture(
            episodes=(_episode(start=other, end=_local("2026-04-12T00:00:00")),)
        )

        assert _decide(capture) == EPISODE_NOT_FOUND

    def test_two_episodes_on_the_local_date_are_ambiguous(self) -> None:
        capture = _capture(
            episodes=(
                _episode(),
                _episode(
                    start=_local("2026-05-01T00:00:00"),
                    end=_local("2026-05-04T00:00:00"),
                ),
            )
        )

        assert _decide(capture) == EPISODE_AMBIGUOUS

    def test_an_open_episode_on_the_local_date_is_refused(self) -> None:
        capture = _capture(episodes=(_episode(end=None),))

        assert _decide(capture) == EPISODE_OPEN


class TestPeriodCompatibility:
    def test_divergent_source_start_is_refused(self) -> None:
        capture = _capture(
            episodes=(_episode(start=_local("2026-05-01T00:00:00")),)
        )
        period = _period(start=_local("2026-05-02T00:00:00"), local_date=date(2026, 5, 2))

        assert _decide(capture, period=period) == EPISODE_NOT_FOUND

    def test_divergent_source_start_on_the_same_date_is_a_period_mismatch(
        self,
    ) -> None:
        capture = _capture(
            episodes=(_episode(start=_local("2026-05-01T00:00:00")),)
        )
        period = _period(start=_local("2026-05-01T00:00:01"))

        assert _decide(capture, period=period) == PERIOD_MISMATCH

    def test_divergent_source_end_is_refused(self) -> None:
        capture = _capture(episodes=(_episode(end=_local("2026-05-04T00:00:00")),))

        assert _decide(capture) == PERIOD_MISMATCH

    def test_date_only_source_period_cannot_match_a_more_precise_pair(self) -> None:
        """A date-only capture is local midnight; the local pair keeps its hour.

        No hour is invented for the source and the more precise local value is
        never overwritten: the pair is refused instead.
        """
        capture = _capture(episodes=(_episode(),))
        period = _period(
            start=_local("2026-05-01T08:30:00"),
            end=_local("2026-05-03T10:15:00"),
        )

        assert _decide(capture, period=period) == PERIOD_MISMATCH


class TestFreshness:
    def test_expired_capture_is_refused(self) -> None:
        capture = _capture(
            episodes=(_episode(),),
            captured_at=INSPECTED_AT,
        )

        assert (
            _decide(capture, now=INSPECTED_AT + CONFIRMATION_TTL + timedelta(seconds=1))
            == CAPTURE_EXPIRED
        )

    def test_future_capture_is_refused(self) -> None:
        capture = _capture(
            episodes=(_episode(),),
            captured_at=NOW + timedelta(seconds=1),
        )

        assert _decide(capture) == CAPTURE_FROM_FUTURE

    def test_capture_older_than_the_local_inspection_is_refused(self) -> None:
        """A previous confirmation is never a reusable authorization."""
        capture = _capture(
            episodes=(_episode(),),
            captured_at=INSPECTED_AT - timedelta(minutes=30),
        )

        assert _decide(capture) == CAPTURE_BEFORE_INSPECTION


class TestIncompleteEvidence:
    @pytest.mark.parametrize("reason", STRUCTURAL_REFUSALS)
    def test_a_unique_looking_partial_listing_never_confirms(self, reason: str) -> None:
        capture = _capture(episodes=(_episode(),), incomplete_reason=reason)

        assert _decide(capture) == reason

    def test_unconfirmed_identity_is_refused_even_with_a_matching_episode(
        self,
    ) -> None:
        capture = _capture(episodes=(_episode(),), identity_confirmed=False)

        assert _decide(capture) == SOURCE_IDENTITY_UNCONFIRMED

    def test_completeness_precedes_identity_and_uniqueness(self) -> None:
        capture = _capture(
            episodes=(_episode(), _episode()),
            identity_confirmed=False,
            incomplete_reason=SOURCE_CAPTURE_PAGINATED,
        )

        assert _decide(capture) == SOURCE_CAPTURE_PAGINATED


class TestEvidenceContract:
    def test_capture_carries_no_local_database_timestamp(self) -> None:
        """``updated_at`` of the local row is never source evidence (D3)."""
        names = {field.name for field in dataclasses.fields(SourceHistoryCapture)}

        assert names == {
            "identity_confirmed",
            "episodes",
            "captured_at",
            "incomplete_reason",
        }

    def test_decision_accepts_only_normalized_evidence_and_clocks(self) -> None:
        parameters = set(inspect.signature(decide_pair_confirmation).parameters)

        assert parameters == {"period", "capture", "inspected_at", "now"}

    def test_decision_returns_a_constant_reason_code(self) -> None:
        assert _decide(_capture(episodes=(_episode(),))) == CONFIRMATION_CONFIRMED
        assert _decide(_capture()) == EPISODE_NOT_FOUND

    def test_operation_lock_key_is_distinct_from_the_other_coordination_locks(
        self,
    ) -> None:
        from apps.census.orchestration import ADVISORY_LOCK_KEY
        from apps.census.stale_admissions import STALE_ADMISSION_SWEEP_LOCK_KEY
        from apps.ingestion.management.commands.run_exit_reconciliation_runtime import (
            HOURLY_LOCK_KEY,
            RECOVERY_LOCK_KEY,
        )

        other_keys = {
            ADVISORY_LOCK_KEY,
            STALE_ADMISSION_SWEEP_LOCK_KEY,
            HOURLY_LOCK_KEY,
            RECOVERY_LOCK_KEY,
        }
        assert STALE_PAIR_SOURCE_LOCK_KEY not in other_keys
