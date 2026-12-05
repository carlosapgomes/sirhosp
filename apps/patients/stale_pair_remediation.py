"""Read-only planning of simple stale-admission duplicate pairs (RSDP-S1).

Selects only the simple cohort of design D1: canonical admission groups of one
patient, one source system and one ``America/Bahia`` local admission date that
contain exactly two rows with identical known admission starts, one open and
one valid closed row, and at least one open ``StaleAdmissionCase``. Everything
else is counted under a constant exclusion reason and left untouched.

Planning is deliberately inert: it performs no source access, no login, no
database write and no job scheduling. Source confirmation and the bounded
apply arrive in later slices and are absent here. Exclusions never repair
relations or clinical pendencies; they only block the pair for this
operation.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from django.core.exceptions import ObjectDoesNotExist

from apps.patients.admission_merge import build_relation_registry
from apps.patients.models import (
    Admission,
    AdmissionSourceAlias,
    StaleAdmissionCase,
)
from apps.patients.services import TZ_ADMISSION_IDENTITY
from apps.pending_items.models import STATUS_ACTIVE, PendingItem

DEFAULT_INSPECTED_PAIRS = 20
"""Default local inspection bound; source/apply modes keep their own cap."""

EXCLUSION_COMPLEX_GROUP = "complex_group"
EXCLUSION_PAIR_SHAPE = "pair_shape"
EXCLUSION_DISTINCT_START = "distinct_admission_start"
EXCLUSION_INVALID_CLOSED_PERIOD = "invalid_closed_period"
EXCLUSION_MISSING_OPEN_CASE = "missing_open_case"
EXCLUSION_ACTIVE_PENDING_ITEM = "active_pending_item"
EXCLUSION_SINGLETON_CONFLICT = "singleton_relation_conflict"
EXCLUSION_ALIAS_CONFLICT = "alias_conflict"
EXCLUSION_MERGED_DESCENDANT = "merged_descendant"


@dataclass(frozen=True)
class StalePairCandidate:
    """One planned pair: the two canonical rows and their local date.

    The primary keys only establish the deterministic plan order (the lower
    primary key wins the merge, as everywhere else); the plan exposes no
    patient identity, record number or source key.
    """

    lower_pk_admission_id: int
    higher_pk_admission_id: int
    local_admission_date: date


@dataclass(frozen=True)
class StalePairPlan:
    """Pure local plan: bounded inspected candidates and exclusion counts."""

    inspected_limit: int
    candidate_groups: int
    inspected_groups: int
    eligible: tuple[StalePairCandidate, ...]
    exclusions: dict[str, int]

    @property
    def excluded_total(self) -> int:
        return sum(self.exclusions.values())

    @property
    def truncated(self) -> bool:
        """True when candidate groups exist beyond the inspected bound."""
        return self.candidate_groups > self.inspected_groups


def build_stale_pair_plan(*, limit: Optional[int] = None) -> StalePairPlan:
    """Build the bounded read-only plan over the local database.

    Candidate groups are ordered by their lowest primary key; ``limit``
    bounds the number of groups *inspected*, so refused candidates consume
    the budget and are never replenished from beyond it.
    """
    inspected_limit = DEFAULT_INSPECTED_PAIRS if limit is None else limit
    candidate_groups = [
        members
        for members in _canonical_groups()
        if len(members) > 1  # a single canonical row cannot be a pair
    ]
    candidate_groups.sort(key=lambda members: min(row.pk for row in members))
    inspected = candidate_groups[:inspected_limit]

    eligible: list[StalePairCandidate] = []
    exclusions: dict[str, int] = defaultdict(int)
    for members in inspected:
        reason, candidate = _classify(members)
        if candidate is not None:
            eligible.append(candidate)
        elif reason is not None:
            exclusions[reason] += 1

    return StalePairPlan(
        inspected_limit=inspected_limit,
        candidate_groups=len(candidate_groups),
        inspected_groups=len(inspected),
        eligible=tuple(eligible),
        exclusions=dict(exclusions),
    )


def _local_date(value: datetime) -> date:
    return value.astimezone(TZ_ADMISSION_IDENTITY).date()


def _canonical_groups() -> list[list[Admission]]:
    """Canonical rows grouped by patient, source system and local date.

    Rows without a known start cannot be placed on a local date and never
    form a group (design D1 requires an identical, known start).
    """
    groups: dict[tuple[int, str, date], list[Admission]] = defaultdict(list)
    rows = Admission.objects.filter(admission_date__isnull=False).order_by("pk")
    for admission in rows:
        if admission.admission_date is None:
            continue  # filtered above; kept explicit for type narrowing
        key = (
            admission.patient_id,
            admission.source_system,
            _local_date(admission.admission_date),
        )
        groups[key].append(admission)
    return list(groups.values())


def _classify(
    members: list[Admission],
) -> tuple[Optional[str], Optional[StalePairCandidate]]:
    """Decide one candidate group in a fixed, documented exclusion order.

    Returns the constant exclusion reason with no candidate, or no reason
    with the planned candidate.
    """
    if len(members) != 2:
        return EXCLUSION_COMPLEX_GROUP, None
    lower_pk, higher_pk = members

    open_rows = [row for row in members if row.discharge_date is None]
    closed_rows = [row for row in members if row.discharge_date is not None]
    if len(open_rows) != 1 or len(closed_rows) != 1:
        return EXCLUSION_PAIR_SHAPE, None
    closed = closed_rows[0]

    start = lower_pk.admission_date
    if start is None or higher_pk.admission_date != start:
        return EXCLUSION_DISTINCT_START, None
    if closed.discharge_date is None or closed.discharge_date < start:
        return EXCLUSION_INVALID_CLOSED_PERIOD, None

    admission_ids = (lower_pk.pk, higher_pk.pk)
    if not _has_open_case(admission_ids):
        return EXCLUSION_MISSING_OPEN_CASE, None
    if _has_active_pending_item(admission_ids):
        return EXCLUSION_ACTIVE_PENDING_ITEM, None
    if _has_singleton_conflict(lower_pk=lower_pk, higher_pk=higher_pk):
        return EXCLUSION_SINGLETON_CONFLICT, None
    if _has_alias_conflict(lower_pk=lower_pk, higher_pk=higher_pk):
        return EXCLUSION_ALIAS_CONFLICT, None
    if _has_merged_descendant(admission_ids):
        return EXCLUSION_MERGED_DESCENDANT, None

    return (
        None,
        StalePairCandidate(
            lower_pk_admission_id=lower_pk.pk,
            higher_pk_admission_id=higher_pk.pk,
            local_admission_date=_local_date(start),
        ),
    )


def _has_open_case(admission_ids: tuple[int, int]) -> bool:
    """At least one unresolved suspicion case on either row (design D1)."""
    return StaleAdmissionCase.objects.filter(
        admission_id__in=admission_ids,
        resolved_at__isnull=True,
    ).exists()


def _has_active_pending_item(admission_ids: tuple[int, int]) -> bool:
    """An active clinical pending item would follow the merged episode."""
    return PendingItem.objects.filter(
        admission_id__in=admission_ids,
        status=STATUS_ACTIVE,
    ).exists()


def _holds_related_row(admission: Admission, accessor: str) -> bool:
    """Whether a reverse one-to-one accessor resolves to an attached row."""
    try:
        getattr(admission, accessor)
    except ObjectDoesNotExist:
        return False
    return True


def _has_singleton_conflict(*, lower_pk: Admission, higher_pk: Admission) -> bool:
    """A one-to-one relation occupies both rows (per the merge registry).

    The merge only repoints a singleton relation when the winner's slot is
    free; two attached singletons would stay split between the canonical row
    and a merged row, so this operation refuses the pair instead of
    consolidating clinical state it cannot restore.
    """
    for accessor, disposition in build_relation_registry().items():
        if not disposition.one_to_one:
            continue
        if _holds_related_row(lower_pk, accessor) and _holds_related_row(
            higher_pk, accessor
        ):
            return True
    return False


def _has_alias_conflict(*, lower_pk: Admission, higher_pk: Admission) -> bool:
    """The merged row's key must resolve the winner after the merge.

    Alias keys are globally unique per source system, so an existing mapping
    of the higher-pk row's current key to an admission outside the pair would
    leave it unresolvable once that row is hidden. Ownership by either pair
    member is compatible: the merge moves the merged row's aliases to the
    canonical row before ensuring the key.
    """
    return (
        AdmissionSourceAlias.objects.filter(
            source_system=higher_pk.source_system,
            alias_key=higher_pk.source_admission_key,
        )
        .exclude(admission_id__in=(lower_pk.pk, higher_pk.pk))
        .exists()
    )


def _has_merged_descendant(admission_ids: tuple[int, int]) -> bool:
    """Both rows must be canonical leaves for this operation's boundary.

    A descendant already merged into one of the rows widens the merge chain
    beyond the two rows this operation can validate, merge and restore.
    """
    return Admission.all_objects.filter(
        merged_into_id__in=admission_ids,
    ).exists()
