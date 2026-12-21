"""Unit tests for the pure patient-flow findings classifier (R1-R3).

Covers closed codes/labels/severity, 48h expiration of
``recent_encounter_without_admission``, escalation to
``census_without_admission_overdue``, discharge suppression,
fail-closed future timestamps, and newborn priority preservation.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.ingestion.patient_flow_findings import (
    _FINDING_SPECS,
    ALL_FINDING_CODES,
    CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE,
    CODE_NEWBORN_WAITING_REGISTRATION,
    CODE_POSSIBLE_NEWBORN_COMPANION,
    CODE_RECENT_ADMISSION_AWAITING_FIRST_EVOLUTION,
    CODE_RECENT_ENCOUNTER_WITHOUT_ADMISSION,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    classify_patient_finding,
)

BAHIA = ZoneInfo("America/Bahia")
NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=BAHIA)
SECTOR_3A = "3 6 - 3A - OBSTETRÍCIA CLÍNICA - HGRS"
SECTOR_3A_CODE = "654"
IT_JARGON_TERMS = (
    "legado",
    "legacy",
    "espelho",
    "mirror",
    "órfã",
    "orfa",
    "fallback",
    "payload",
    "pipeline",
    "ingestion",
    "run",
)


class TestOverdueFindingContract:
    def test_overdue_code_and_spec_contract(self):
        assert CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE == "census_without_admission_overdue"
        assert CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE in ALL_FINDING_CODES

        label, severity, requires_manual_review = _FINDING_SPECS[
            CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE
        ]
        assert label == "Presença no censo sem internação há mais de 48h"
        assert severity == SEVERITY_WARNING
        assert requires_manual_review is True

    def test_overdue_label_has_no_it_jargon(self):
        label, _, _ = _FINDING_SPECS[CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE]
        lowered = label.casefold()
        for term in IT_JARGON_TERMS:
            assert term not in lowered


class TestRecentEncounterWindowAndExpiration:
    def test_recent_outcome_within_48h_stays_informational(self):
        finding = classify_patient_finding(
            now=NOW,
            latest_outcome_at=NOW - timedelta(hours=24),
        )
        assert finding is not None
        assert finding.code == CODE_RECENT_ENCOUNTER_WITHOUT_ADMISSION
        assert finding.severity == SEVERITY_INFO
        assert finding.requires_manual_review is False

    def test_recent_outcome_at_exact_48h_boundary_stays_informational(self):
        finding = classify_patient_finding(
            now=NOW,
            latest_outcome_at=NOW - timedelta(hours=48),
        )
        assert finding is not None
        assert finding.code == CODE_RECENT_ENCOUNTER_WITHOUT_ADMISSION

    def test_outcome_over_48h_escalates_to_overdue(self):
        finding = classify_patient_finding(
            now=NOW,
            latest_outcome_at=NOW - timedelta(hours=48, seconds=1),
        )
        assert finding is not None
        assert finding.code == CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE
        assert finding.label == "Presença no censo sem internação há mais de 48h"
        assert finding.severity == SEVERITY_WARNING
        assert finding.requires_manual_review is True

    def test_future_outcome_fails_closed(self):
        assert (
            classify_patient_finding(
                now=NOW,
                latest_outcome_at=NOW + timedelta(minutes=1),
            )
            is None
        )

    def test_superseded_expired_outcome_does_not_escalate(self):
        assert (
            classify_patient_finding(
                now=NOW,
                latest_admission_created_at=NOW - timedelta(hours=10),
                latest_outcome_at=NOW - timedelta(hours=72),
            )
            is None
        )


class TestSustainedCensusWithoutAdmissionOverdue:
    def test_sustained_presence_over_48h_without_admission_returns_overdue(self):
        finding = classify_patient_finding(
            now=NOW,
            active_census_since=NOW - timedelta(hours=48, seconds=1),
        )
        assert finding is not None
        assert finding.code == CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE

    def test_sustained_presence_at_exact_48h_does_not_trigger(self):
        assert (
            classify_patient_finding(
                now=NOW,
                active_census_since=NOW - timedelta(hours=48),
            )
            is None
        )

    def test_sustained_presence_with_old_discharge_over_48h_returns_overdue(self):
        finding = classify_patient_finding(
            now=NOW,
            active_census_since=NOW - timedelta(hours=72),
            latest_discharge_at=NOW - timedelta(hours=48, seconds=1),
        )
        assert finding is not None
        assert finding.code == CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE

    @pytest.mark.parametrize(
        "discharge_delta",
        [
            timedelta(hours=0),
            timedelta(hours=12),
            timedelta(hours=48),
        ],
    )
    def test_recent_discharge_within_48h_suppresses_overdue(self, discharge_delta):
        assert (
            classify_patient_finding(
                now=NOW,
                active_census_since=NOW - timedelta(hours=72),
                latest_discharge_at=NOW - discharge_delta,
            )
            is None
        )

    def test_future_discharge_fails_closed_and_allows_overdue(self):
        finding = classify_patient_finding(
            now=NOW,
            active_census_since=NOW - timedelta(hours=72),
            latest_discharge_at=NOW + timedelta(hours=1),
        )
        assert finding is not None
        assert finding.code == CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE

    def test_future_active_census_since_fails_closed(self):
        assert (
            classify_patient_finding(
                now=NOW,
                active_census_since=NOW + timedelta(minutes=1),
            )
            is None
        )

    def test_active_admission_blocks_overdue_and_keeps_active_rules(self):
        finding = classify_patient_finding(
            now=NOW,
            has_active_admission=True,
            active_admission_date=NOW - timedelta(hours=10),
            latest_outcome_at=NOW - timedelta(hours=72),
            active_census_since=NOW - timedelta(hours=72),
        )
        assert finding is not None
        assert finding.code == CODE_RECENT_ADMISSION_AWAITING_FIRST_EVOLUTION


class TestNewbornPriorityOverOverdue:
    def test_newborn_0_to_4d_beats_expired_outcome_and_sustained_presence(self):
        finding = classify_patient_finding(
            now=NOW,
            date_of_birth=(NOW - timedelta(days=2)).date(),
            latest_outcome_at=NOW - timedelta(hours=72),
            active_census_since=NOW - timedelta(hours=72),
        )
        assert finding is not None
        assert finding.code == CODE_NEWBORN_WAITING_REGISTRATION

    def test_companion_5_to_28d_in_3a_beats_expired_outcome_and_sustained_presence(
        self,
    ):
        finding = classify_patient_finding(
            now=NOW,
            date_of_birth=(NOW - timedelta(days=10)).date(),
            sector=SECTOR_3A,
            sector_code=SECTOR_3A_CODE,
            latest_outcome_at=NOW - timedelta(hours=72),
            active_census_since=NOW - timedelta(hours=72),
        )
        assert finding is not None
        assert finding.code == CODE_POSSIBLE_NEWBORN_COMPANION
