"""Stale-admission duplicate-pair remediation CLI (RSDP-S1/S2/S4).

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

``--apply --limit N --label ... --backup-ref ... --maintenance-confirmed``
arrives with RSDP-S4: it recaptures the source for at most ``N`` inspected
pairs (never more than twenty) and applies only the confirmed eligible subset
as one transactional batch. Without ``--validated-canary`` it accepts at most
five inspected pairs; more than five up to twenty requires an operator
attested, intact, non-reverted 1-5 merge batch of this operation. Every
authorization argument is validated before the source session or any write.
The command never automates deployment, writer pause/drain, backup or a real
apply: those remain separate operator authorizations.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.ingestion.extractors.stale_pair_source_confirmation import (
    SourceConfirmationAbortedError,
    SourceConfirmationReadError,
    StalePairSourceConfirmationProvider,
    StalePairSourceReader,
)
from apps.patients.backfill import STALE_PAIR_BACKFILL_OPERATION
from apps.patients.models import Admission
from apps.patients.services import TZ_ADMISSION_IDENTITY
from apps.patients.stale_pair_apply import (
    ACTIVE_INGESTION_RUN,
    APPLY_CAP_WITHOUT_CANARY,
    ConfirmedStalePair,
    StalePairApplyError,
    StalePairCanaryError,
    StalePairSignature,
    active_admission_work_exists,
    apply_confirmed_pairs,
    build_pair_signature,
    validate_canary_reference,
)
from apps.patients.stale_pair_remediation import (
    CONFIRMATION_CONFIRMED,
    DEFAULT_INSPECTED_PAIRS,
    MAX_SOURCE_INSPECTED_PAIRS,
    PAIR_CHANGED,
    SOURCE_ERROR,
    SourceHistoryCapture,
    StalePairCandidate,
    StalePairPeriod,
    StalePairPlan,
    acquire_stale_pair_source_lock,
    build_stale_pair_plan,
    decide_pair_confirmation,
    release_stale_pair_source_lock,
)

logger = logging.getLogger(__name__)

_MODE_DRY_RUN = "dry-run"
_MODE_CONFIRM_SOURCE = "confirm-source"
_MODE_APPLY = "apply"

_LIMIT_NOT_POSITIVE_MESSAGE = "--limit must be a positive integer."
_CONFIRM_SOURCE_REQUIRES_LIMIT_MESSAGE = (
    "--confirm-source requires an explicit positive --limit "
    f"(at most {MAX_SOURCE_INSPECTED_PAIRS} inspected pairs)."
)
_CONFIRM_SOURCE_LIMIT_CAP_MESSAGE = (
    f"--confirm-source accepts at most {MAX_SOURCE_INSPECTED_PAIRS} "
    "inspected pairs per invocation."
)
_SOURCE_LIMIT_CAP_MESSAGE = (
    f"This mode accepts at most {MAX_SOURCE_INSPECTED_PAIRS} inspected "
    "pairs per invocation."
)
_DRY_RUN_WITH_CONFIRM_SOURCE_MESSAGE = (
    "--dry-run cannot be combined with --confirm-source."
)
_APPLY_WITH_DRY_RUN_MESSAGE = "--dry-run cannot be combined with --apply."
_APPLY_WITH_CONFIRM_SOURCE_MESSAGE = (
    "--confirm-source cannot be combined with --apply."
)
_APPLY_REQUIRES_LIMIT_MESSAGE = (
    "--apply requires an explicit positive --limit "
    f"(at most {MAX_SOURCE_INSPECTED_PAIRS} inspected pairs)."
)
_APPLY_REQUIRES_LABEL_MESSAGE = (
    "--apply requires a non-empty --label identifying the operation."
)
_APPLY_REQUIRES_BACKUP_REF_MESSAGE = (
    "--apply requires a non-empty --backup-ref identifying the backup."
)
_APPLY_REQUIRES_MAINTENANCE_MESSAGE = (
    "--apply requires --maintenance-confirmed asserting the coordinated "
    "writer window."
)
_APPLY_REQUIRES_CANARY_MESSAGE = (
    f"--apply above {APPLY_CAP_WITHOUT_CANARY} inspected pairs requires "
    "--validated-canary with the UUID of an intact, non-reverted batch of "
    f"1-{APPLY_CAP_WITHOUT_CANARY} merges of this operation."
)
_CANARY_REFERENCE_MESSAGE = (
    "--validated-canary does not resolve to an intact, non-reverted batch "
    f"of 1-{APPLY_CAP_WITHOUT_CANARY} merges of this operation."
)
_APPLY_ABORTED_MESSAGE = (
    "stale-pair apply aborted; the whole batch rolled back with zero writes."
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

    candidate: StalePairCandidate
    period: StalePairPeriod
    patient_record: str
    signature: Optional[StalePairSignature] = None


def _utc_now() -> datetime:
    """Instant of one local inspection or decision step (patched in tests)."""
    return timezone.now()


class Command(BaseCommand):
    help = (
        "Plan simple stale-admission duplicate pairs locally (default and "
        "--dry-run), confirm up to N of them on the source with a read-only "
        "one-shot session (--confirm-source --limit N) and apply the confirmed "
        "subset as one reversible batch (--apply --limit N --label ... "
        "--backup-ref ... --maintenance-confirmed, with --validated-canary for "
        "more than five inspected pairs). Prints aggregate counters and batch "
        "UUIDs only; it never persists a source snapshot, creates ingestion "
        "runs, schedules jobs, deploys, pauses writers or takes a backup."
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
                "Recapture the source and apply the confirmed eligible "
                "subset as one reversible batch. Requires --limit, --label, "
                "--backup-ref and --maintenance-confirmed; more than "
                f"{APPLY_CAP_WITHOUT_CANARY} inspected pairs also require "
                "--validated-canary."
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
                f"{MAX_SOURCE_INSPECTED_PAIRS} for --confirm-source and "
                "--apply). A larger explicit value in the local modes widens "
                "only that local inspection."
            ),
        )
        parser.add_argument(
            "--label",
            type=str,
            default=None,
            help=(
                "Non-empty operator label recorded in the batch provenance "
                "of every audit row (apply only; never echoed to output)."
            ),
        )
        parser.add_argument(
            "--backup-ref",
            dest="backup_ref",
            type=str,
            default=None,
            help=(
                "Non-empty backup reference recorded in the batch provenance "
                "(apply only; the command never verifies the backup itself)."
            ),
        )
        parser.add_argument(
            "--maintenance-confirmed",
            dest="maintenance_confirmed",
            action="store_true",
            help=(
                "Operator attestation that the coordinated maintenance "
                "window is active (writers paused/drained and backup "
                "verified). Required by --apply; never automated here."
            ),
        )
        parser.add_argument(
            "--validated-canary",
            dest="validated_canary",
            type=str,
            default=None,
            help=(
                "UUID of an intact, non-reverted batch of 1-"
                f"{APPLY_CAP_WITHOUT_CANARY} merges of this operation, "
                "required by --apply above "
                f"{APPLY_CAP_WITHOUT_CANARY} inspected pairs. It is the "
                "operator's explicit attestation of the canary review."
            ),
        )

    def handle(self, *args, **options) -> None:
        limit = options["limit"]
        confirm_source = bool(options["confirm_source"])
        dry_run = bool(options["dry_run"])
        apply_requested = bool(options["apply"])
        label = (options["label"] or "").strip()
        backup_ref = (options["backup_ref"] or "").strip()
        validated_canary_raw = (options["validated_canary"] or "").strip()

        if limit is not None and limit <= 0:
            raise CommandError(_LIMIT_NOT_POSITIVE_MESSAGE)
        if apply_requested:
            validated_canary = self._validate_apply_options(
                dry_run=dry_run,
                confirm_source=confirm_source,
                limit=limit,
                label=label,
                backup_ref=backup_ref,
                maintenance_confirmed=bool(options["maintenance_confirmed"]),
                validated_canary_raw=validated_canary_raw,
            )
            self._apply(
                limit=limit,
                label=label,
                backup_ref=backup_ref,
                validated_canary=validated_canary,
            )
            return
        if confirm_source:
            self._validate_confirm_source_options(
                dry_run=dry_run, limit=limit
            )
            self._confirm_source(limit=limit)
            return

        plan = build_stale_pair_plan(limit=limit)
        self._print_plan(plan, mode=_MODE_DRY_RUN)
        self.stdout.write("Nothing was mutated (dry-run default).")

    # ------------------------------------------------------------------
    # Mode validation (before any effect)
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_confirm_source_options(
        *, dry_run: bool, limit: int | None
    ) -> None:
        """Refuse invalid source-check arguments before any source access."""
        if dry_run:
            raise CommandError(_DRY_RUN_WITH_CONFIRM_SOURCE_MESSAGE)
        if limit is None:
            raise CommandError(_CONFIRM_SOURCE_REQUIRES_LIMIT_MESSAGE)
        if limit > MAX_SOURCE_INSPECTED_PAIRS:
            raise CommandError(_CONFIRM_SOURCE_LIMIT_CAP_MESSAGE)

    @staticmethod
    def _validate_apply_options(
        *,
        dry_run: bool,
        confirm_source: bool,
        limit: int | None,
        label: str,
        backup_ref: str,
        maintenance_confirmed: bool,
        validated_canary_raw: str,
    ) -> Optional[uuid.UUID]:
        """Validate every apply authorization before source access or write."""
        if dry_run:
            raise CommandError(_APPLY_WITH_DRY_RUN_MESSAGE)
        if confirm_source:
            raise CommandError(_APPLY_WITH_CONFIRM_SOURCE_MESSAGE)
        if limit is None:
            raise CommandError(_APPLY_REQUIRES_LIMIT_MESSAGE)
        if limit > MAX_SOURCE_INSPECTED_PAIRS:
            raise CommandError(_SOURCE_LIMIT_CAP_MESSAGE)
        if not label:
            raise CommandError(_APPLY_REQUIRES_LABEL_MESSAGE)
        if not backup_ref:
            raise CommandError(_APPLY_REQUIRES_BACKUP_REF_MESSAGE)
        if not maintenance_confirmed:
            raise CommandError(_APPLY_REQUIRES_MAINTENANCE_MESSAGE)
        if limit > APPLY_CAP_WITHOUT_CANARY and not validated_canary_raw:
            raise CommandError(_APPLY_REQUIRES_CANARY_MESSAGE)
        if not validated_canary_raw:
            return None
        try:
            return validate_canary_reference(validated_canary_raw)
        except StalePairCanaryError:
            raise CommandError(_CANARY_REFERENCE_MESSAGE) from None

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
        self._capture_one(
            reader, observation, inspected_at=inspected_at, counts=counts
        )

    def _capture_one(
        self,
        reader: StalePairSourceReader,
        observation: StalePairObservation,
        *,
        inspected_at: datetime,
        counts: dict[str, int],
    ) -> Optional[SourceHistoryCapture]:
        """Read one candidate and return its capture only when confirmed."""
        try:
            capture = reader.read_patient_history(
                patient_record=observation.patient_record
            )
        except SourceConfirmationReadError:
            counts[SOURCE_ERROR] += 1
            return None
        reason = decide_pair_confirmation(
            period=observation.period,
            capture=capture,
            inspected_at=inspected_at,
            now=_utc_now(),
        )
        counts[reason] += 1
        if reason == CONFIRMATION_CONFIRMED:
            return capture
        return None

    # ------------------------------------------------------------------
    # Bounded, reversible apply (RSDP-S4)
    # ------------------------------------------------------------------

    def _apply(
        self,
        *,
        limit: int,
        label: str,
        backup_ref: str,
        validated_canary: Optional[uuid.UUID],
    ) -> None:
        """Recapture the source and apply the confirmed subset as one batch."""
        plan = build_stale_pair_plan(limit=limit)
        self._print_plan(plan, mode=_MODE_APPLY)
        inspected_at = _utc_now()
        observations, pair_changed = self._load_observations(
            plan.eligible, with_signature=True
        )
        counts: defaultdict[str, int] = defaultdict(int)
        if pair_changed:
            counts[PAIR_CHANGED] = pair_changed

        ready: list[StalePairObservation] = []
        for observation in observations:
            if active_admission_work_exists(
                patient_record=observation.patient_record
            ):
                counts[ACTIVE_INGESTION_RUN] += 1
                continue
            ready.append(observation)
        if not ready:
            self._print_capture(dict(counts))
            self._print_nothing_applied(dict(counts))
            return
        if not acquire_stale_pair_source_lock():
            self.stdout.write(
                "stale-pair apply: result=refused reason=source_lock_held"
            )
            return

        confirmed: list[ConfirmedStalePair] = []
        try:
            try:
                provider = self.source_provider_class()
                with provider.open() as reader:
                    for observation in ready:
                        capture = self._capture_one(
                            reader,
                            observation,
                            inspected_at=inspected_at,
                            counts=counts,
                        )
                        if capture is not None:
                            confirmed.append(
                                self._confirmed_pair(observation, capture)
                            )
            except SourceConfirmationAbortedError:
                self.stdout.write(
                    "source capture: aborted=true reason=source_session_failed"
                )
                raise CommandError(_SESSION_ABORTED_MESSAGE) from None

            self._print_capture(dict(counts))
            if not confirmed:
                self._print_nothing_applied(dict(counts))
                return
            result = apply_confirmed_pairs(
                pairs=tuple(confirmed),
                label=label,
                backup_ref=backup_ref,
                validated_canary=validated_canary,
                inspected_at=inspected_at,
                clock=_utc_now,
            )
        except StalePairCanaryError:
            self.stdout.write(
                "stale-pair apply: aborted=true "
                "reason=canary_reference_invalid"
            )
            raise CommandError(_CANARY_REFERENCE_MESSAGE) from None
        except StalePairApplyError:
            self.stdout.write(
                "stale-pair apply: aborted=true "
                "reason=batch_precondition_failed"
            )
            raise CommandError(_APPLY_ABORTED_MESSAGE) from None
        except CommandError:
            raise
        except Exception as exc:
            logger.error(
                "stale-pair apply aborted: error_type=%s", type(exc).__name__
            )
            self.stdout.write(
                "stale-pair apply: aborted=true reason=batch_failed"
            )
            raise CommandError(_APPLY_ABORTED_MESSAGE) from None
        finally:
            release_stale_pair_source_lock()

        refused = sum(counts.values()) - counts.get(CONFIRMATION_CONFIRMED, 0)
        self.stdout.write(
            f"stale-pair apply: operation={result.operation} "
            f"batch_uuid={result.batch_uuid} merges={result.merges} "
            f"refused={refused}"
        )

    @staticmethod
    def _confirmed_pair(
        observation: StalePairObservation, capture: SourceHistoryCapture
    ) -> ConfirmedStalePair:
        """Bind one confirmed capture to its pre-capture structural boundary."""
        if observation.signature is None:
            raise StalePairApplyError(
                "The pair has no pre-capture signature; refusing to apply it."
            )
        return ConfirmedStalePair(
            candidate=observation.candidate,
            period=observation.period,
            patient_record=observation.patient_record,
            capture=capture,
            signature=observation.signature,
        )

    def _load_observations(
        self,
        candidates: tuple[StalePairCandidate, ...],
        *,
        with_signature: bool = False,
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
            observation = self._build_observation(
                candidate, rows, with_signature=with_signature
            )
            if observation is None:
                pair_changed += 1
            else:
                observations.append(observation)
        return tuple(observations), pair_changed

    @staticmethod
    def _build_observation(
        candidate: StalePairCandidate,
        rows: dict[int, Admission],
        *,
        with_signature: bool = False,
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
        signature = (
            build_pair_signature(lower=lower, higher=higher)
            if with_signature
            else None
        )
        return StalePairObservation(
            candidate=candidate,
            period=StalePairPeriod(
                local_admission_date=local_date,
                admission_start=lower.admission_date,
                discharge_end=closed.discharge_date,
            ),
            patient_record=patient.patient_source_key,
            signature=signature,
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

    def _print_capture(self, counts: dict[str, int]) -> None:
        """Print the apply capture counters (no identity or captured content)."""
        checked = sum(counts.values())
        confirmed = counts.get(CONFIRMATION_CONFIRMED, 0)
        self.stdout.write(
            "source capture: "
            f"checked={checked} confirmed={confirmed} "
            f"refused={checked - confirmed}"
        )
        for reason, count in sorted(counts.items()):
            if reason == CONFIRMATION_CONFIRMED:
                continue
            self.stdout.write(f"capture reason={reason} count={count}")

    def _print_nothing_applied(self, counts: dict[str, int]) -> None:
        """Distinguish an honestly empty invocation from a committed batch."""
        refused = sum(counts.values()) - counts.get(CONFIRMATION_CONFIRMED, 0)
        self.stdout.write(
            "stale-pair apply: "
            f"operation={STALE_PAIR_BACKFILL_OPERATION} "
            f"batch_uuid=none merges=0 refused={refused}"
        )
        self.stdout.write(
            "Nothing was mutated (no eligible pair was confirmed in this "
            "invocation)."
        )
