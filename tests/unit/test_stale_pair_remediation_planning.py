"""Read-only planning of simple stale-admission duplicate pairs (RSDP-S1).

Covers design D1: canonical two-row groups of one patient, source system and
``America/Bahia`` local admission date, with identical known admission starts,
one open and one valid closed row and at least one open suspicion case, plus
every exclusion of the simple cohort (complex groups, pair shape, periods,
missing cases, active pending items, singleton/alias clashes and unsafe merged
state). Planning never mutates clinical rows, suspicion cases, relations or
queues. All fixtures are synthetic; the production source is never contacted.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    Admission,
    AdmissionSourceAlias,
    Patient,
    StaleAdmissionCase,
)
from apps.patients.stale_pair_remediation import (
    DEFAULT_INSPECTED_PAIRS,
    EXCLUSION_ACTIVE_PENDING_ITEM,
    EXCLUSION_ALIAS_CONFLICT,
    EXCLUSION_COMPLEX_GROUP,
    EXCLUSION_DISTINCT_START,
    EXCLUSION_INVALID_CLOSED_PERIOD,
    EXCLUSION_MERGED_DESCENDANT,
    EXCLUSION_MISSING_OPEN_CASE,
    EXCLUSION_PAIR_SHAPE,
    EXCLUSION_SINGLETON_CONFLICT,
    StalePairCandidate,
    build_stale_pair_plan,
)
from apps.pending_items.models import (
    STATUS_ACTIVE,
    STATUS_RESOLVED,
    PendingItem,
    PendingItemCategory,
    PendingItemType,
)
from apps.summaries.models import AdmissionSummaryState

TZ_LOCAL = ZoneInfo("America/Bahia")
DAY = "2026-05-01"
DISCHARGE = "2026-05-03T10:00:00"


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
    *,
    source_system: str = "tasy",
) -> Admission:
    return Admission.objects.create(
        patient=patient,
        source_system=source_system,
        source_admission_key=key,
        admission_date=start,
        discharge_date=end,
        source_patient_reference=f"PRONT-REF-{key}",
    )


def _make_case(
    admission: Admission, *, resolved: bool = False
) -> StaleAdmissionCase:
    run = IngestionRun.objects.create(status="succeeded")
    at = _dt("2026-05-02T06:00:00")
    return StaleAdmissionCase.objects.create(
        admission=admission,
        first_absence_run=run,
        first_absence_at=at,
        last_absence_run=run,
        last_absence_at=at,
        resolved_at=at if resolved else None,
        resolution_reason="reappeared" if resolved else "",
    )


def _make_pair(key: str) -> tuple[Patient, Admission, Admission]:
    """Eligible shape: identical known start, open row first (lower pk)."""
    patient = _make_patient(key)
    opened = _make_admission(patient, f"{key}-OPEN", _dt(f"{DAY}T08:00:00"))
    closed = _make_admission(
        patient, f"{key}-CLOSED", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
    )
    _make_case(opened)
    return patient, opened, closed


def _make_complex_group(key: str) -> None:
    """Three canonical rows on one local date: always refused."""
    patient = _make_patient(key)
    opened = _make_admission(patient, f"{key}-OPEN", _dt(f"{DAY}T08:00:00"))
    _make_admission(
        patient, f"{key}-CLOSED-A", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
    )
    _make_admission(
        patient,
        f"{key}-CLOSED-B",
        _dt(f"{DAY}T08:00:00"),
        _dt("2026-05-04T10:00:00"),
    )
    _make_case(opened)


def _pending_item(admission: Admission) -> PendingItem:
    category = PendingItemCategory.objects.create(
        name="Categoria Sintetica", slug="categoria-sintetica"
    )
    item_type = PendingItemType.objects.create(
        name="Tipo Sintetico",
        slug="tipo-sintetico-rsdp",
        category=category,
        profile="registro-simples",
        requires_description=False,
    )
    return PendingItem.objects.create(
        admission=admission,
        item_type=item_type,
        description="pendencia sintetica",
    )


def _state_snapshot() -> dict:
    """Structural state that a read-only planner must never change."""
    return {
        "admissions": list(
            Admission.all_objects.order_by("pk").values_list(
                "pk", "updated_at", "discharge_date", "merged_into_id", "ward", "bed"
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
        "aliases": list(
            AdmissionSourceAlias.objects.order_by("pk").values_list(
                "pk", "admission_id", "alias_key"
            )
        ),
        "ingestion_runs": list(
            IngestionRun.objects.order_by("pk").values_list("pk", "status")
        ),
    }


# ---------------------------------------------------------------------------
# R1 - simple cohort selection and deterministic bounded order
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSimpleCohort:
    def test_simple_pair_with_an_open_case_is_planned(self) -> None:
        _, opened, closed = _make_pair("S1")

        plan = build_stale_pair_plan()

        assert plan.eligible == (
            StalePairCandidate(
                lower_pk_admission_id=opened.pk,
                higher_pk_admission_id=closed.pk,
                local_admission_date=date(2026, 5, 1),
            ),
        )
        assert plan.exclusions == {}
        assert plan.inspected_groups == 1
        assert plan.truncated is False

    def test_open_case_on_the_closed_row_is_enough(self) -> None:
        patient = _make_patient("S2")
        opened = _make_admission(patient, "S2-OPEN", _dt(f"{DAY}T08:00:00"))
        closed = _make_admission(
            patient, "S2-CLOSED", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        _make_case(closed)

        plan = build_stale_pair_plan()

        assert [candidate.higher_pk_admission_id for candidate in plan.eligible] == [
            closed.pk
        ]
        assert plan.eligible[0].lower_pk_admission_id == opened.pk

    def test_closed_row_may_be_the_lower_pk(self) -> None:
        patient = _make_patient("S3")
        closed = _make_admission(
            patient, "S3-CLOSED", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        opened = _make_admission(patient, "S3-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == (
            StalePairCandidate(
                lower_pk_admission_id=closed.pk,
                higher_pk_admission_id=opened.pk,
                local_admission_date=date(2026, 5, 1),
            ),
        )

    def test_pairs_are_ordered_by_lowest_pk(self) -> None:
        _, first_open, first_closed = _make_pair("S4")
        _, second_open, second_closed = _make_pair("S5")
        _, third_open, third_closed = _make_pair("S6")

        plan = build_stale_pair_plan()

        assert [candidate.lower_pk_admission_id for candidate in plan.eligible] == [
            first_open.pk,
            second_open.pk,
            third_open.pk,
        ]
        assert plan.eligible == build_stale_pair_plan().eligible

    def test_grouping_uses_the_america_bahia_local_date(self) -> None:
        patient = _make_patient("S7")
        # 2026-05-01T02:00Z is 2026-04-30 23:00 in America/Bahia.
        start = datetime(2026, 5, 1, 2, 0, tzinfo=timezone.utc)
        opened = _make_admission(patient, "S7-OPEN", start)
        closed = _make_admission(
            patient, "S7-CLOSED", start, datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc)
        )
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == (
            StalePairCandidate(
                lower_pk_admission_id=opened.pk,
                higher_pk_admission_id=closed.pk,
                local_admission_date=date(2026, 4, 30),
            ),
        )

    def test_source_system_is_part_of_the_group_key(self) -> None:
        patient = _make_patient("S8")
        opened = _make_admission(patient, "S8-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_admission(
            patient,
            "S8-OTHER-SYSTEM",
            _dt(f"{DAY}T08:00:00"),
            _dt(DISCHARGE),
            source_system="legacy",
        )
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.candidate_groups == 0

    def test_inspected_candidates_are_limited_by_lowest_pk(self) -> None:
        _, first_open, first_closed = _make_pair("S9")
        _, second_open, second_closed = _make_pair("S10")
        _make_pair("S11")

        plan = build_stale_pair_plan(limit=2)

        assert plan.candidate_groups == 3
        assert plan.inspected_groups == 2
        assert plan.truncated is True
        assert plan.eligible == (
            StalePairCandidate(
                lower_pk_admission_id=first_open.pk,
                higher_pk_admission_id=first_closed.pk,
                local_admission_date=date(2026, 5, 1),
            ),
            StalePairCandidate(
                lower_pk_admission_id=second_open.pk,
                higher_pk_admission_id=second_closed.pk,
                local_admission_date=date(2026, 5, 1),
            ),
        )

    def test_default_limit_is_the_default_inspected_pairs(self) -> None:
        plan = build_stale_pair_plan()

        assert plan.inspected_limit == DEFAULT_INSPECTED_PAIRS

    def test_explicit_local_limit_reaches_a_pair_after_twenty_refusals(self) -> None:
        for index in range(20):
            _make_complex_group(f"L{index:02d}")
        _, opened, closed = _make_pair("L-ELIGIBLE")

        default_plan = build_stale_pair_plan()
        wider_plan = build_stale_pair_plan(limit=21)

        assert default_plan.eligible == ()
        assert default_plan.inspected_groups == 20
        assert default_plan.exclusions == {EXCLUSION_COMPLEX_GROUP: 20}
        assert default_plan.truncated is True
        assert wider_plan.eligible == (
            StalePairCandidate(
                lower_pk_admission_id=opened.pk,
                higher_pk_admission_id=closed.pk,
                local_admission_date=date(2026, 5, 1),
            ),
        )
        assert wider_plan.inspected_groups == 21
        assert wider_plan.exclusions == {EXCLUSION_COMPLEX_GROUP: 20}
        assert wider_plan.truncated is False


# ---------------------------------------------------------------------------
# R2 - every exclusion is explicit and never repaired
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestExclusions:
    def test_three_canonical_rows_are_a_complex_group(self) -> None:
        patient = _make_patient("E1")
        opened = _make_admission(patient, "E1-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_admission(
            patient, "E1-CLOSED-A", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        _make_admission(
            patient, "E1-CLOSED-B", _dt(f"{DAY}T08:00:00"), _dt("2026-05-04T10:00:00")
        )
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_COMPLEX_GROUP: 1}

    def test_two_open_rows_have_an_invalid_pair_shape(self) -> None:
        patient = _make_patient("E2")
        opened = _make_admission(patient, "E2-OPEN-A", _dt(f"{DAY}T08:00:00"))
        _make_admission(patient, "E2-OPEN-B", _dt(f"{DAY}T08:00:00"))
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_PAIR_SHAPE: 1}

    def test_two_closed_rows_have_an_invalid_pair_shape(self) -> None:
        patient = _make_patient("E3")
        first = _make_admission(
            patient, "E3-CLOSED-A", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        _make_admission(
            patient, "E3-CLOSED-B", _dt(f"{DAY}T08:00:00"), _dt("2026-05-04T10:00:00")
        )
        _make_case(first)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_PAIR_SHAPE: 1}

    def test_different_starts_on_the_same_local_date_are_excluded(self) -> None:
        patient = _make_patient("E4")
        opened = _make_admission(patient, "E4-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_admission(
            patient, "E4-CLOSED", _dt(f"{DAY}T09:00:00"), _dt(DISCHARGE)
        )
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_DISTINCT_START: 1}

    def test_invalid_closed_period_is_excluded(self) -> None:
        patient = _make_patient("E5")
        opened = _make_admission(patient, "E5-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_admission(
            patient, "E5-CLOSED", _dt(f"{DAY}T08:00:00"), _dt("2026-04-30T10:00:00")
        )
        _make_case(opened)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_INVALID_CLOSED_PERIOD: 1}

    def test_pair_without_an_open_case_is_excluded(self) -> None:
        patient = _make_patient("E6")
        opened = _make_admission(patient, "E6-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_admission(
            patient, "E6-CLOSED", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        _make_case(opened, resolved=True)

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_MISSING_OPEN_CASE: 1}

    def test_active_pending_item_is_excluded_without_mutation(self) -> None:
        _, opened, _ = _make_pair("E7")
        item = _pending_item(opened)
        before = _state_snapshot()

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_ACTIVE_PENDING_ITEM: 1}
        item.refresh_from_db()
        assert item.status == STATUS_ACTIVE
        assert item.finalized_at is None
        assert _state_snapshot() == before

    def test_resolved_pending_item_does_not_exclude_the_pair(self) -> None:
        _, opened, _ = _make_pair("E8")
        item = _pending_item(opened)
        item.status = STATUS_RESOLVED
        item.finalized_at = _dt("2026-05-02T10:00:00")
        item.save(update_fields=["status", "finalized_at", "updated_at"])

        plan = build_stale_pair_plan()

        assert len(plan.eligible) == 1
        assert plan.exclusions == {}

    def test_singleton_relation_conflict_is_excluded(self) -> None:
        _, opened, closed = _make_pair("E9")
        for admission in (opened, closed):
            AdmissionSummaryState.objects.create(
                admission=admission,
                coverage_start=date(2026, 5, 1),
                coverage_end=date(2026, 5, 3),
            )

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_SINGLETON_CONFLICT: 1}
        assert AdmissionSummaryState.objects.count() == 2

    def test_single_singleton_relation_is_compatible(self) -> None:
        _, opened, _ = _make_pair("E10")
        AdmissionSummaryState.objects.create(
            admission=opened,
            coverage_start=date(2026, 5, 1),
            coverage_end=date(2026, 5, 3),
        )

        plan = build_stale_pair_plan()

        assert len(plan.eligible) == 1
        assert plan.exclusions == {}

    def test_conflicting_alias_is_excluded(self) -> None:
        _, _, closed = _make_pair("E11")
        other = _make_admission(
            _make_patient("E11-OTHER"),
            "E11-OTHER-ROW",
            _dt("2026-04-01T08:00:00"),
        )
        AdmissionSourceAlias.objects.create(
            admission=other,
            source_system=closed.source_system,
            alias_key=closed.source_admission_key,
        )

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_ALIAS_CONFLICT: 1}

    def test_alias_already_pointing_at_the_lower_pk_is_compatible(self) -> None:
        _, opened, closed = _make_pair("E12")
        AdmissionSourceAlias.objects.create(
            admission=opened,
            source_system=closed.source_system,
            alias_key=closed.source_admission_key,
        )

        plan = build_stale_pair_plan()

        assert len(plan.eligible) == 1
        assert plan.exclusions == {}

    def test_alias_owned_by_the_higher_pk_row_is_compatible(self) -> None:
        _, opened, closed = _make_pair("E12B")
        AdmissionSourceAlias.objects.create(
            admission=closed,
            source_system=closed.source_system,
            alias_key=closed.source_admission_key,
        )
        before = _state_snapshot()

        plan = build_stale_pair_plan()

        assert plan.eligible == (
            StalePairCandidate(
                lower_pk_admission_id=opened.pk,
                higher_pk_admission_id=closed.pk,
                local_admission_date=date(2026, 5, 1),
            ),
        )
        assert plan.exclusions == {}
        assert _state_snapshot() == before

    def test_merged_descendant_is_excluded(self) -> None:
        _, _, closed = _make_pair("E13")
        child = _make_admission(
            _make_patient("E13-CHILD"), "E13-CHILD-ROW", _dt(f"{DAY}T08:00:00")
        )
        child.merged_into = closed
        child.save(update_fields=["merged_into", "updated_at"])

        plan = build_stale_pair_plan()

        assert plan.eligible == ()
        assert plan.exclusions == {EXCLUSION_MERGED_DESCENDANT: 1}
        child.refresh_from_db()
        assert child.merged_into_id == closed.pk

    def test_excluded_candidates_consume_the_inspection_budget(self) -> None:
        complex_patient = _make_patient("E14")
        complex_open = _make_admission(
            complex_patient, "E14-OPEN", _dt(f"{DAY}T08:00:00")
        )
        _make_admission(
            complex_patient, "E14-CLOSED-A", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        _make_admission(
            complex_patient,
            "E14-CLOSED-B",
            _dt(f"{DAY}T08:00:00"),
            _dt("2026-05-04T10:00:00"),
        )
        _make_case(complex_open)
        _make_pair("E15")

        first_plan = build_stale_pair_plan(limit=1)
        second_plan = build_stale_pair_plan(limit=2)

        assert first_plan.inspected_groups == 1
        assert first_plan.eligible == ()
        assert first_plan.exclusions == {EXCLUSION_COMPLEX_GROUP: 1}
        assert first_plan.truncated is True
        assert len(second_plan.eligible) == 1
        assert second_plan.inspected_groups == 2


# ---------------------------------------------------------------------------
# R3 - planning is strictly read-only
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestReadOnlyPlanning:
    def test_planning_changes_no_rows_or_timestamps(self) -> None:
        _make_pair("R1")
        _make_pair("R2")
        complex_patient = _make_patient("R3")
        opened = _make_admission(complex_patient, "R3-OPEN", _dt(f"{DAY}T08:00:00"))
        _make_admission(
            complex_patient, "R3-CLOSED-A", _dt(f"{DAY}T08:00:00"), _dt(DISCHARGE)
        )
        _make_admission(
            complex_patient,
            "R3-CLOSED-B",
            _dt(f"{DAY}T08:00:00"),
            _dt("2026-05-05T10:00:00"),
        )
        _make_case(opened)
        _pending_item(opened)
        before = _state_snapshot()

        plan = build_stale_pair_plan()

        assert len(plan.eligible) == 2
        assert _state_snapshot() == before
