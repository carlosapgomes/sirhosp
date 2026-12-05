"""Planning and source confirmation of simple stale-admission pairs.

RSDP-S1 selects only the simple cohort of design D1: canonical admission
groups of one patient, one source system and one ``America/Bahia`` local
admission date that contain exactly two rows with identical known admission
starts, one open and one valid closed row, and at least one open
``StaleAdmissionCase``. Everything else is counted under a constant exclusion
reason and left untouched.

RSDP-S2 owns the confirmation contract of design D3 as a pure decision: a
pair may proceed only when one source capture is structurally complete, has a
confirmed source identity, is fresh for the current invocation and holds
exactly one closed episode on the pair's local admission date with an
explicit normalized start and end identical to the locally mirrored period.
The decision receives already normalized evidence and clock instants; it
never reads the database, Playwright, ``updated_at`` or any local timestamp.

Planning is deliberately inert: it performs no source access, no login, no
database write and no job scheduling. Source confirmation reads the source
through the ingestion connector but persists nothing, and the bounded apply
arrives in a later slice. Exclusions and refusals never repair relations or
clinical pendencies; they only block the pair for this operation.

RSDP-S3 adds one pure bridge (:func:`pair_merge_authorization`): a capture
that :func:`decide_pair_confirmation` confirmed in this invocation becomes the
``AdmissionSourceConfirmation``/fingerprint pair the merge re-validates under
row locks. It performs no I/O and is consumed by the apply wiring of RSDP-S4.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

from django.core.exceptions import ObjectDoesNotExist
from django.db import connection

from apps.patients.admission_merge import (
    AdmissionSourceConfirmation,
    SourceEpisode,
    build_relation_registry,
    source_confirmation_fingerprint,
)
from apps.patients.models import (
    Admission,
    AdmissionSourceAlias,
    StaleAdmissionCase,
)
from apps.patients.services import TZ_ADMISSION_IDENTITY
from apps.pending_items.models import STATUS_ACTIVE, PendingItem

DEFAULT_INSPECTED_PAIRS = 20
"""Default local inspection bound; source/apply modes keep their own cap."""

MAX_SOURCE_INSPECTED_PAIRS = 20
"""Hard cap of inspected pairs in the modes that access the source (D2)."""

STALE_PAIR_SOURCE_LOCK_KEY = 31082028
"""Advisory lock key serializing the invocations that access the source.

Deliberately different from the census orchestrator (``31082024``), the safety
sweep (``31082025``) and the exit-reconciliation runtime (``31082026`` /
``31082027``) keys: source reads of this operation must neither block nor be
blocked by those coordination locks.
"""

CONFIRMATION_TTL = timedelta(minutes=10)
"""Freshness window of one source capture (design D3)."""

EXCLUSION_COMPLEX_GROUP = "complex_group"
EXCLUSION_PAIR_SHAPE = "pair_shape"
EXCLUSION_DISTINCT_START = "distinct_admission_start"
EXCLUSION_INVALID_CLOSED_PERIOD = "invalid_closed_period"
EXCLUSION_MISSING_OPEN_CASE = "missing_open_case"
EXCLUSION_ACTIVE_PENDING_ITEM = "active_pending_item"
EXCLUSION_SINGLETON_CONFLICT = "singleton_relation_conflict"
EXCLUSION_ALIAS_CONFLICT = "alias_conflict"
EXCLUSION_MERGED_DESCENDANT = "merged_descendant"

CONFIRMATION_CONFIRMED = "confirmed"
"""The pair may proceed to locked apply revalidation (design D3)."""

SOURCE_CAPTURE_EMPTY = "source_capture_empty"
SOURCE_CAPTURE_PAGINATED = "source_capture_paginated"
SOURCE_TOTAL_MISMATCH = "source_total_mismatch"
SOURCE_ROWS_SKIPPED = "source_rows_skipped"
SOURCE_TABLE_TRUNCATED = "source_table_truncated"
SOURCE_FORMAT_UNEXPECTED = "source_format_unexpected"
SOURCE_IDENTITY_UNCONFIRMED = "source_identity_unconfirmed"
SOURCE_ERROR = "source_error"
"""Completeness/identity/transport refusals of one source capture."""

EPISODE_NOT_FOUND = "episode_not_found"
EPISODE_AMBIGUOUS = "episode_ambiguous"
EPISODE_OPEN = "episode_open"
PERIOD_MISMATCH = "precision_or_period_mismatch"
"""Episode uniqueness, explicit-exit and period precision refusals (D3)."""

CAPTURE_EXPIRED = "capture_expired"
CAPTURE_FROM_FUTURE = "capture_from_future"
CAPTURE_BEFORE_INSPECTION = "capture_before_inspection"
"""Freshness refusals: capture age, impossible instants and reused evidence."""

PAIR_CHANGED = "pair_changed"
"""The planned pair no longer has the confirmed local shape (concurrent
change); it is not read from the source and nothing is mutated."""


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


# ---------------------------------------------------------------------------
# Source confirmation contract (RSDP-S2, design D3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceAdmissionEpisode:
    """One source admission episode normalized by the mirror contract.

    ``starts_at`` and ``ends_at`` are the instants the admissions mirror
    stores for its snapshot period: a date-only source cell becomes local
    midnight. ``ends_at`` stays ``None`` while the source shows no explicit
    exit, so the decision can refuse it instead of inferring a discharge.
    """

    starts_at: datetime
    ends_at: Optional[datetime]


@dataclass(frozen=True)
class SourceHistoryCapture:
    """In-memory evidence of one complete source read.

    The capture never leaves the authorized runtime: it carries the confirmed
    source identity flag, the normalized episodes, the real instant the
    listing was observed and, when the listing could not prove completeness,
    the constant reason that invalidates it. There is deliberately no local
    database timestamp here: ``updated_at`` is never source evidence.
    """

    identity_confirmed: bool
    episodes: tuple[SourceAdmissionEpisode, ...]
    captured_at: datetime
    incomplete_reason: Optional[str] = None

    @property
    def complete(self) -> bool:
        """True only when the whole source listing was considered."""
        return self.incomplete_reason is None


@dataclass(frozen=True)
class StalePairPeriod:
    """Locally mirrored period of one planned pair.

    ``local_admission_date`` is the pair's ``America/Bahia`` date; the start
    and the closed end are the mirrored instants the source episode must
    reproduce exactly.
    """

    local_admission_date: date
    admission_start: datetime
    discharge_end: datetime


def decide_pair_confirmation(
    *,
    period: StalePairPeriod,
    capture: SourceHistoryCapture,
    inspected_at: datetime,
    now: datetime,
) -> str:
    """Decide one pair from normalized evidence only (design D3).

    Evaluation order is fixed: completeness, identity, freshness, then
    episode uniqueness and period precision. A structural gap therefore wins
    over any plausible-looking row, and no partial listing can ever look
    unique.

    ``inspected_at`` is the instant this invocation inspected the pair locally
    (the floor for acceptable evidence) and ``now`` the instant of the
    decision (the ceiling). Evidence captured before the inspection belongs to
    a previous invocation and is never a reusable authorization; evidence
    older than :data:`CONFIRMATION_TTL` is expired.

    Returns a constant reason code: ``confirmed`` or the refusal. No hour is
    invented and nothing is written; a date-only source period can therefore
    never match a more precise local period, and is refused instead of
    overwriting it.
    """
    if capture.incomplete_reason is not None:
        return capture.incomplete_reason
    if not capture.identity_confirmed:
        return SOURCE_IDENTITY_UNCONFIRMED
    if capture.captured_at > now:
        return CAPTURE_FROM_FUTURE
    if capture.captured_at < inspected_at:
        return CAPTURE_BEFORE_INSPECTION
    if now - capture.captured_at > CONFIRMATION_TTL:
        return CAPTURE_EXPIRED

    episodes_on_date = [
        episode
        for episode in capture.episodes
        if _local_date(episode.starts_at) == period.local_admission_date
    ]
    if not episodes_on_date:
        return EPISODE_NOT_FOUND
    if len(episodes_on_date) > 1:
        return EPISODE_AMBIGUOUS

    episode = episodes_on_date[0]
    if episode.ends_at is None:
        return EPISODE_OPEN
    if (
        episode.starts_at != period.admission_start
        or episode.ends_at != period.discharge_end
    ):
        return PERIOD_MISMATCH
    return CONFIRMATION_CONFIRMED


# ---------------------------------------------------------------------------
# Bridge from the confirmed capture to the merge contract (RSDP-S3)
# ---------------------------------------------------------------------------

_PAIR_EPISODE_KEY = "pair-confirmed-episode"
"""Structural digest component of the derived merge episode.

The S2 capture deliberately carries no source admission key, and
``SourceEpisode.source_admission_key`` only participates inside the SHA-256
fingerprint (it is never stored, logged or audited). A constant structural
value keeps the key out of the domain bridge without fabricating source
evidence.
"""


class PairConfirmationNotConfirmed(Exception):
    """The pair was not confirmed; no merge authorization may be derived."""


@dataclass(frozen=True)
class PairMergeAuthorization:
    """Merge-contract view of one confirmed pair (D5 application input)."""

    confirmation: AdmissionSourceConfirmation
    fingerprint: str


def pair_merge_authorization(
    *,
    patient_record: str,
    period: StalePairPeriod,
    capture: SourceHistoryCapture,
    decision: str,
) -> PairMergeAuthorization:
    """Translate one confirmed S2 capture into the merge contract.

    ``decision`` must be the value :func:`decide_pair_confirmation` returned
    for the same ``period`` and ``capture`` in this invocation; anything but
    ``confirmed`` refuses instead of deriving an authorization. The freshness
    instant stays the provider's real ``captured_at``: no local admission
    timestamp is ever used as source evidence.
    """
    if decision != CONFIRMATION_CONFIRMED:
        raise PairConfirmationNotConfirmed(
            "The source confirmation did not confirm this pair; refusing to "
            "derive a merge authorization."
        )
    episodes_on_date = [
        episode
        for episode in capture.episodes
        if _local_date(episode.starts_at) == period.local_admission_date
    ]
    if len(episodes_on_date) != 1:
        raise PairConfirmationNotConfirmed(
            "The confirmed capture no longer holds exactly one episode on "
            "the pair's local date; refusing to derive a merge authorization."
        )
    episode = episodes_on_date[0]
    if episode.ends_at is None:
        raise PairConfirmationNotConfirmed(
            "The confirmed capture has no explicit exit; refusing to derive "
            "a merge authorization."
        )
    confirmation = AdmissionSourceConfirmation(
        patient_record=patient_record,
        local_admission_date=period.local_admission_date,
        captured_at=capture.captured_at,
        failed=not capture.complete or not capture.identity_confirmed,
        episodes=(
            SourceEpisode(
                source_admission_key=_PAIR_EPISODE_KEY,
                admission_start=episode.starts_at,
                admission_end=episode.ends_at,
            ),
        ),
    )
    return PairMergeAuthorization(
        confirmation=confirmation,
        fingerprint=source_confirmation_fingerprint(confirmation),
    )


# ---------------------------------------------------------------------------
# Operation coordination lock (design D4)
# ---------------------------------------------------------------------------


def acquire_stale_pair_source_lock() -> bool:
    """Try to acquire the stale-pair source coordination lock (non-blocking).

    Serializes the invocations of this operation that access the source
    system. Contention is a refusal, never an unbounded wait; the lock does
    not replace coordination with the regular ingestion writers.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_lock(%s)", [STALE_PAIR_SOURCE_LOCK_KEY]
        )
        (acquired,) = cursor.fetchone()
    return bool(acquired)


def release_stale_pair_source_lock() -> bool:
    """Release the stale-pair source coordination lock."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_unlock(%s)", [STALE_PAIR_SOURCE_LOCK_KEY]
        )
        (released,) = cursor.fetchone()
    return bool(released)
