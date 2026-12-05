"""Merge authorization derived from a confirmed RSDP-S2 source capture.

Pure domain tests: the source capture of design D3 is translated into the
merge contract only after :func:`decide_pair_confirmation` returned
``confirmed``, and the freshness instant stays the provider's real capture
instant — never a local admission timestamp. No Playwright, database or
production source participates.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from apps.patients.admission_merge import source_confirmation_fingerprint
from apps.patients.stale_pair_remediation import (
    CAPTURE_EXPIRED,
    CONFIRMATION_CONFIRMED,
    EPISODE_OPEN,
    PERIOD_MISMATCH,
    PairConfirmationNotConfirmed,
    SourceAdmissionEpisode,
    SourceHistoryCapture,
    StalePairPeriod,
    pair_merge_authorization,
)

TZ_LOCAL = ZoneInfo("America/Bahia")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ_LOCAL)


def _period(*, local_date: str = "2026-05-01") -> StalePairPeriod:
    return StalePairPeriod(
        local_admission_date=date.fromisoformat(local_date),
        admission_start=_dt("2026-05-01T08:00:00"),
        discharge_end=_dt("2026-05-03T10:00:00"),
    )


def _capture(
    *episodes: SourceAdmissionEpisode,
    captured_at: datetime | None = None,
) -> SourceHistoryCapture:
    return SourceHistoryCapture(
        identity_confirmed=True,
        episodes=episodes,
        captured_at=captured_at or _dt("2026-05-04T12:00:00"),
    )


def _closed_episode() -> SourceAdmissionEpisode:
    return SourceAdmissionEpisode(
        starts_at=_dt("2026-05-01T08:00:00"),
        ends_at=_dt("2026-05-03T10:00:00"),
    )


class TestPairMergeAuthorization:
    def test_confirmed_capture_becomes_merge_authorization(self) -> None:
        capture = _capture(_closed_episode())

        authorization = pair_merge_authorization(
            patient_record="P_SOURCE_1",
            period=_period(),
            capture=capture,
            decision=CONFIRMATION_CONFIRMED,
        )

        confirmation = authorization.confirmation
        assert confirmation.failed is False
        assert confirmation.local_admission_date == date(2026, 5, 1)
        # Freshness is the real observation instant, never a local timestamp.
        assert confirmation.captured_at == capture.captured_at
        assert len(confirmation.episodes) == 1
        episode = confirmation.episodes[0]
        assert episode.admission_start == _dt("2026-05-01T08:00:00")
        assert episode.admission_end == _dt("2026-05-03T10:00:00")
        assert authorization.fingerprint == source_confirmation_fingerprint(
            confirmation
        )

    def test_episodes_from_other_dates_are_not_carried(self) -> None:
        other_day = SourceAdmissionEpisode(
            starts_at=_dt("2026-04-01T08:00:00"),
            ends_at=_dt("2026-04-02T10:00:00"),
        )

        authorization = pair_merge_authorization(
            patient_record="P_SOURCE_1",
            period=_period(),
            capture=_capture(other_day, _closed_episode()),
            decision=CONFIRMATION_CONFIRMED,
        )

        assert len(authorization.confirmation.episodes) == 1
        assert authorization.confirmation.episodes[0].admission_end == _dt(
            "2026-05-03T10:00:00"
        )

    @pytest.mark.parametrize(
        "decision", [CAPTURE_EXPIRED, EPISODE_OPEN, PERIOD_MISMATCH]
    )
    def test_non_confirmed_decision_refuses(self, decision: str) -> None:
        with pytest.raises(PairConfirmationNotConfirmed):
            pair_merge_authorization(
                patient_record="P_SOURCE_1",
                period=_period(),
                capture=_capture(_closed_episode()),
                decision=decision,
            )

    def test_ambiguous_capture_on_the_pair_date_refuses(self) -> None:
        duplicate_episode = SourceAdmissionEpisode(
            starts_at=_dt("2026-05-01T09:00:00"),
            ends_at=_dt("2026-05-03T10:00:00"),
        )
        with pytest.raises(PairConfirmationNotConfirmed):
            pair_merge_authorization(
                patient_record="P_SOURCE_1",
                period=_period(),
                capture=_capture(_closed_episode(), duplicate_episode),
                decision=CONFIRMATION_CONFIRMED,
            )

    def test_open_episode_refuses(self) -> None:
        with pytest.raises(PairConfirmationNotConfirmed):
            pair_merge_authorization(
                patient_record="P_SOURCE_1",
                period=_period(),
                capture=_capture(
                    SourceAdmissionEpisode(
                        starts_at=_dt("2026-05-01T08:00:00"),
                        ends_at=None,
                    )
                ),
                decision=CONFIRMATION_CONFIRMED,
            )
