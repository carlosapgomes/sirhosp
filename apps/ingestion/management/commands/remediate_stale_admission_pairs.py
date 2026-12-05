"""Stale-admission duplicate-pair remediation CLI (RSDP-S1/S2).

Default and ``--dry-run`` print aggregate local planning counts only: candidate
groups, inspected pairs (bounded by ``--limit``), eligible pairs of the simple
cohort and exclusions by constant reason. The command never logs in to the
source, writes to the database or schedules jobs in these modes.

``--confirm-source --limit N`` adds the read-only source confirmation of
RSDP-S2: at most ``N`` (never more than twenty) locally planned pairs are
checked on the source through a dedicated one-shot session. Only aggregate
counters by constant refusal reason are printed; no patient record, source
key, rendered date or captured content is emitted, and no clinical record,
ingestion run or job is created.

``--apply`` stays unavailable before any source access or write in this
delivery: the bounded, reversible apply arrives in a later slice.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.ingestion.extractors.stale_pair_source_confirmation import (
    SourceConfirmationAbortedError,
    SourceConfirmationReadError,
    StalePairSourceConfirmationProvider,
    StalePairSourceReader,
)
from apps.patients.models import Admission
from apps.patients.services import TZ_ADMISSION_IDENTITY
from apps.patients.stale_pair_remediation import (
    CONFIRMATION_CONFIRMED,
    DEFAULT_INSPECTED_PAIRS,
    MAX_SOURCE_INSPECTED_PAIRS,
    PAIR_CHANGED,
    SOURCE_ERROR,
    StalePairCandidate,
    StalePairPeriod,
    StalePairPlan,
    acquire_stale_pair_source_lock,
    build_stale_pair_plan,
    decide_pair_confirmation,
    release_stale_pair_source_lock,
)

_MODE_DRY_RUN = "dry-run"
_MODE_CONFIRM_SOURCE = "confirm-source"

_LIMIT_NOT_POSITIVE_MESSAGE = "--limit must be a positive integer."
_CONFIRM_SOURCE_REQUIRES_LIMIT_MESSAGE = (
    "--confirm-source requires an explicit positive --limit "
    f"(at most {MAX_SOURCE_INSPECTED_PAIRS} inspected pairs)."
)
_CONFIRM_SOURCE_LIMIT_CAP_MESSAGE = (
    f"--confirm-source accepts at most {MAX_SOURCE_INSPECTED_PAIRS} "
    "inspected pairs per invocation."
)
_DRY_RUN_WITH_CONFIRM_SOURCE_MESSAGE = (
    "--dry-run cannot be combined with --confirm-source."
)
_APPLY_UNAVAILABLE_MESSAGE = (
    "--apply is not available in this delivery: no write path is enabled, so "
    "nothing was read from the source and nothing was persisted."
)
_LOCK_HELD_MESSAGE = (
    "another invocation already holds the operation lock; no source access "
    "was attempted."
)
_SESSION_ABORTED_MESSAGE = (
    "The source confirmation session aborted; see the sanitized output above."
)


@dataclass(frozen=True)
class StalePairObservation:
    """Local preflight facts of one planned pair, read before source access."""

    period: StalePairPeriod
    patient_record: str


def _utc_now() -> datetime:
    """Instant of one local inspection or decision step (patched in tests)."""
    return timezone.now()


class Command(BaseCommand):
    help = (
        "Plan simple stale-admission duplicate pairs locally (default and "
        "--dry-run) and, with --confirm-source --limit N, confirm up to N of "
        "them on the source with a read-only one-shot session. Prints "
        "aggregate counters only; it never persists a source snapshot, "
        "creates ingestion runs, schedules jobs or applies a merge."
    )

    # Dependency injection for tests: replaced by a synthetic provider.
    source_provider_class = StalePairSourceConfirmationProvider

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help=(
                "Explicit form of the default mode: plan locally with no "
                "source access, write or job."
            ),
        )
        parser.add_argument(
            "--confirm-source",
            action="store_true",
            help=(
                "Read the source history of the planned pairs to confirm the "
                "pair's closed episode, with no persistence. Requires an "
                f"explicit positive --limit of at most "
                f"{MAX_SOURCE_INSPECTED_PAIRS} inspected pairs."
            ),
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help=(
                "Not available in this delivery: the bounded, reversible "
                "apply arrives in a later slice. The flag is refused before "
                "any source access or write."
            ),
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help=(
                "Maximum candidate pairs inspected, refused pairs included "
                f"(positive integer; defaults to {DEFAULT_INSPECTED_PAIRS} for "
                "the local planning modes, required and capped at "
                f"{MAX_SOURCE_INSPECTED_PAIRS} for --confirm-source). A larger "
                "explicit value in the local modes widens only that local "
                "inspection; it does not enable source or apply modes."
            ),
        )

    def handle(self, *args, **options) -> None:
        limit = options["limit"]
        confirm_source = bool(options["confirm_source"])
        dry_run = bool(options["dry_run"])
        self._validate_options(
            confirm_source=confirm_source,
            dry_run=dry_run,
            apply_requested=bool(options["apply"]),
            limit=limit,
        )
        if confirm_source:
            self._confirm_source(limit=limit)
            return

        plan = build_stale_pair_plan(limit=limit)
        self._print_plan(plan, mode=_MODE_DRY_RUN)
        self.stdout.write("Nothing was mutated (dry-run default).")

    # ------------------------------------------------------------------
    # Mode validation (before any effect)
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_options(
        *,
        confirm_source: bool,
        dry_run: bool,
        apply_requested: bool,
        limit: int | None,
    ) -> None:
        """Refuse invalid mode combinations and bounds before any effect."""
        if apply_requested:
            raise CommandError(_APPLY_UNAVAILABLE_MESSAGE)
        if limit is not None and limit <= 0:
            raise CommandError(_LIMIT_NOT_POSITIVE_MESSAGE)
        if not confirm_source:
            return
        if dry_run:
            raise CommandError(_DRY_RUN_WITH_CONFIRM_SOURCE_MESSAGE)
        if limit is None:
            raise CommandError(_CONFIRM_SOURCE_REQUIRES_LIMIT_MESSAGE)
        if limit > MAX_SOURCE_INSPECTED_PAIRS:
            raise CommandError(_CONFIRM_SOURCE_LIMIT_CAP_MESSAGE)

    # ------------------------------------------------------------------
    # Source confirmation (read-only)
    # ------------------------------------------------------------------

    def _confirm_source(self, *, limit: int) -> None:
        """Confirm the bounded eligible subset on the source, writing nothing."""
        plan = build_stale_pair_plan(limit=limit)
        self._print_plan(plan, mode=_MODE_CONFIRM_SOURCE)
        inspected_at = _utc_now()

        observations, pair_changed = self._load_observations(plan.eligible)
        if not observations:
            self._print_confirmation(
                {PAIR_CHANGED: pair_changed} if pair_changed else {}
            )
            return
        if not acquire_stale_pair_source_lock():
            self.stdout.write(
                "source confirmation: result=refused "
                f"reason=source_lock_held ({_LOCK_HELD_MESSAGE})"
            )
            return

        counts: defaultdict[str, int] = defaultdict(int)
        if pair_changed:
            counts[PAIR_CHANGED] = pair_changed
        try:
            provider = self.source_provider_class()
            with provider.open() as reader:
                for observation in observations:
                    self._confirm_one(
                        reader,
                        observation,
                        inspected_at=inspected_at,
                        counts=counts,
                    )
        except SourceConfirmationAbortedError:
            self.stdout.write(
                "source confirmation: aborted=true reason=source_session_failed"
            )
            raise CommandError(_SESSION_ABORTED_MESSAGE) from None
        finally:
            release_stale_pair_source_lock()

        self._print_confirmation(dict(counts))

    def _confirm_one(
        self,
        reader: StalePairSourceReader,
        observation: StalePairObservation,
        *,
        inspected_at: datetime,
        counts: dict[str, int],
    ) -> None:
        """Read and decide one candidate; refusals never replace candidates."""
        try:
            capture = reader.read_patient_history(
                patient_record=observation.patient_record
            )
        except SourceConfirmationReadError:
            counts[SOURCE_ERROR] += 1
            return
        reason = decide_pair_confirmation(
            period=observation.period,
            capture=capture,
            inspected_at=inspected_at,
            now=_utc_now(),
        )
        counts[reason] += 1

    def _load_observations(
        self, candidates: tuple[StalePairCandidate, ...]
    ) -> tuple[tuple[StalePairObservation, ...], int]:
        """Load the pair facts before any source access.

        Re-derives the simple-pair shape from the current rows so a pair that
        changed since planning is refused (``pair_changed``) instead of being
        read. Returns the readable observations and the refused count.
        """
        admission_ids = [
            pk
            for candidate in candidates
            for pk in (
                candidate.lower_pk_admission_id,
                candidate.higher_pk_admission_id,
            )
        ]
        rows = {
            row.pk: row
            for row in Admission.objects.filter(pk__in=admission_ids).select_related(
                "patient"
            )
        }
        observations: list[StalePairObservation] = []
        pair_changed = 0
        for candidate in candidates:
            observation = self._build_observation(candidate, rows)
            if observation is None:
                pair_changed += 1
            else:
                observations.append(observation)
        return tuple(observations), pair_changed

    @staticmethod
    def _build_observation(
        candidate: StalePairCandidate, rows: dict[int, Admission]
    ) -> StalePairObservation | None:
        """Return the pair period and patient record, or None when drifted."""
        lower = rows.get(candidate.lower_pk_admission_id)
        higher = rows.get(candidate.higher_pk_admission_id)
        if lower is None or higher is None:
            return None
        if lower.admission_date is None or higher.admission_date is None:
            return None
        if lower.admission_date != higher.admission_date:
            return None
        closed = lower if lower.discharge_date is not None else higher
        open_row = higher if closed is lower else lower
        if open_row.discharge_date is not None or closed.discharge_date is None:
            return None
        if closed.discharge_date < lower.admission_date:
            return None
        patient = lower.patient
        if patient.pk != higher.patient_id:
            return None
        local_date = lower.admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
        if local_date != candidate.local_admission_date:
            return None
        return StalePairObservation(
            period=StalePairPeriod(
                local_admission_date=local_date,
                admission_start=lower.admission_date,
                discharge_end=closed.discharge_date,
            ),
            patient_record=patient.patient_source_key,
        )

    # ------------------------------------------------------------------
    # Aggregate output (no identity, key, date or captured content)
    # ------------------------------------------------------------------

    def _print_plan(self, plan: StalePairPlan, *, mode: str) -> None:
        truncated = "true" if plan.truncated else "false"
        self.stdout.write(
            f"stale-pair plan: mode={mode} "
            f"limit={plan.inspected_limit} "
            f"candidate_groups={plan.candidate_groups} "
            f"inspected={plan.inspected_groups} "
            f"eligible={len(plan.eligible)} "
            f"excluded={plan.excluded_total} "
            f"truncated={truncated}"
        )
        for reason, count in sorted(plan.exclusions.items()):
            self.stdout.write(f"exclusion reason={reason} count={count}")
        self.stdout.write(f"plan_items={len(plan.eligible)}")

    def _print_confirmation(self, counts: dict[str, int]) -> None:
        checked = sum(counts.values())
        confirmed = counts.get(CONFIRMATION_CONFIRMED, 0)
        self.stdout.write(
            "source confirmation: "
            f"checked={checked} confirmed={confirmed} "
            f"refused={checked - confirmed}"
        )
        for reason, count in sorted(counts.items()):
            if reason == CONFIRMATION_CONFIRMED:
                continue
            self.stdout.write(f"confirmation reason={reason} count={count}")
        self.stdout.write("Nothing was persisted (source confirmation only).")
