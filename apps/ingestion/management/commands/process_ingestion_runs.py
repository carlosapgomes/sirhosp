"""Worker that processes queued IngestionRuns (Slice S2 + S3).

Picks up runs in 'queued' state, plans extraction windows using the
cache-first gap planner, executes extraction only for gaps via the
Playwright connector, ingests events into the canonical model, and
transitions the run to 'succeeded' or 'failed'.

Slice S3 adds:
- Explicit admissions capture step before evolutions extraction.
- Semantics: admission failure => run.failed (evolutions not attempted).
- Preservation: admissions stay persisted even if evolutions fail.
- Run metrics: admissions_seen, admissions_created, admissions_updated.
"""

from __future__ import annotations

import enum
import os
import socket
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.db.utils import OperationalError, ProgrammingError
from django.utils import timezone

from apps.ingestion.batch_closure import try_close_batch
from apps.ingestion.evolution_ingestion import ingest_evolutions as shared_ingest_evolutions
from apps.ingestion.extractors.errors import (
    EmptyAdmissionsSnapshotError,
    ensure_nonempty_batch_admissions,
)
from apps.ingestion.extractors.patient_flow_snapshot import (
    OUTCOME_RECENT_ENCOUNTER_WITHOUT_ADMISSION,
    EncounterRecency,
    PatientFlowSnapshot,
)
from apps.ingestion.extractors.playwright_extractor import (
    DEFAULT_ADMISSION_TIMEOUT_SECONDS,
    PlaywrightEvolutionExtractor,
)
from apps.ingestion.gap_planner import plan_extraction_windows
from apps.ingestion.models import (
    CensusExecutionBatch,
    IngestionRun,
    IngestionRunAttempt,
)
from apps.ingestion.services import (
    admissions_capture_stage_details,
    queue_demographics_only_run,
)

# Default path to internalized legacy Playwright script (MVP path2).
DEFAULT_SCRIPT_PATH = str(
    Path(__file__).resolve().parents[4]
    / "automation"
    / "source_system"
    / "medical_evolution"
    / "path2.py"
)

# Path to the demographics extraction Playwright script.
DEMOGRAPHICS_SCRIPT_PATH = str(
    Path(__file__).resolve().parents[4]
    / "automation"
    / "source_system"
    / "patient_demographics"
    / "extract_patient_demographics.py"
)


class _EncounterFallbackOutcome(enum.Enum):
    """Closed outcomes of the classic encounter fallback (PFIF-S2 R3).

    Mirrors the persistent worker's decision vocabulary (PFIF-S1): only a
    confirmed recent encounter accepts the empty capture; everything else —
    including fallback capture failures — keeps the existing fail-closed or
    retry path.
    """

    RECOGNIZED = "recognized"
    FAILED = "failed"
    NOT_RECENT = "not_recent"


class WorkerHeartbeat:
    """Context manager that periodically refreshes worker_heartbeat_at.

    Starts a daemon background thread that updates run.worker_heartbeat_at
    every ``interval_seconds`` while the worker processes the run. Stops
    automatically when:
    - The context exits (``__exit__``).
    - The run reaches a terminal state (``succeeded`` or ``failed``).

    This allows another process (e.g. stale-recovery) to decide whether
    a ``running`` run is alive based on the heartbeat timestamp alone,
    without needing access to Docker, PID or process namespace.

    Usage::

        with WorkerHeartbeat(run, interval_seconds=60):
            ...  # long-running extraction

    The heartbeat is set to ``timezone.now()`` immediately on entry and
    refreshed every ``interval_seconds`` thereafter until exit or terminal
    state.
    """

    def __init__(
        self,
        run: IngestionRun,
        interval_seconds: float = 60,
    ):
        self._run = run
        self._interval = timedelta(seconds=interval_seconds)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        # Set initial heartbeat immediately.
        self._run.worker_heartbeat_at = timezone.now()
        self._run.save(update_fields=["worker_heartbeat_at"])
        self._start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._stop()

    def _start(self):
        def _beat():
            while not self._stop_event.wait(self._interval.total_seconds()):
                # Refresh from DB to avoid overwriting concurrent state changes.
                # If the run reached terminal state, stop heartbeating.
                try:
                    self._run.refresh_from_db(fields=["status"])
                    if self._run.status in ("succeeded", "failed"):
                        break
                    self._run.worker_heartbeat_at = timezone.now()
                    self._run.save(
                        update_fields=["worker_heartbeat_at"]
                    )
                except (OperationalError, ProgrammingError):
                    # If DB is temporarily unavailable, skip only this beat.
                    # Keep the heartbeat alive so a transient DB issue does not
                    # turn an otherwise healthy long-running job into a stale
                    # recovery candidate.
                    close_old_connections()
                    continue
                except Exception:
                    # Unexpected heartbeat failures should not crash the worker.
                    # Stop heartbeating; stale recovery can later classify the
                    # run if the worker really lost control of it.
                    break

        self._thread = threading.Thread(target=_beat, daemon=True)
        self._thread.start()

    def _stop(self):
        if self._thread is None:
            return
        self._stop_event.set()
        self._thread.join(timeout=5)
        self._thread = None


class Command(BaseCommand):
    help = "Process queued ingestion runs (async worker without Celery)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--script-path",
            type=str,
            default=DEFAULT_SCRIPT_PATH,
            help="Absolute path to integrated legacy connector script path2.py.",
        )
        parser.add_argument(
            "--headless",
            action="store_true",
            default=True,
            help="Run Playwright in headless mode (default: True).",
        )
        parser.add_argument(
            "--no-headless",
            dest="headless",
            action="store_false",
            help="Run Playwright with a visible browser.",
        )
        parser.add_argument(
            "--loop",
            action="store_true",
            help="Run continuously, processing queued runs as they appear.",
        )
        parser.add_argument(
            "--sleep-seconds",
            type=int,
            default=5,
            help="Seconds to sleep when no queued runs are found (default: 5).",
        )

    def handle(self, *args, **options):
        script_path: str = options["script_path"]
        headless: bool = options["headless"]
        loop: bool = options["loop"]
        sleep_seconds: int = options["sleep_seconds"]

        if loop:
            self._run_loop(
                script_path=script_path,
                headless=headless,
                sleep_seconds=sleep_seconds,
            )
        else:
            self._process_once(
                script_path=script_path,
                headless=headless,
            )

    @staticmethod
    def _resolve_worker_label() -> str:
        """Resolve an operational worker label for identifying this process.

        Priority:
        1. SIRHOSP_WORKER_LABEL env var (if set and non-empty).
        2. socket.gethostname() as fallback.
        3. PID suffix to differentiate processes.

        Returns:
            Label in the format '<base>:<pid>'.
        """
        base = os.environ.get("SIRHOSP_WORKER_LABEL", "") or socket.gethostname()
        pid = os.getpid()
        return f"{base}:{pid}"

    @staticmethod
    def _claim_eligible_run() -> IngestionRun | None:
        """Claim the next eligible queued run respecting next_retry_at.

        Eligible = status='queued' AND (next_retry_at IS NULL OR next_retry_at <= now).
        Uses select_for_update(skip_locked=True) for safe concurrent access.
        """
        now = timezone.now()
        from django.db.models import Q

        return (
            IngestionRun.objects
            .select_for_update(skip_locked=True)
            .filter(
                status="queued",
            )
            .filter(
                Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now),
            )
            .order_by("-priority", "pk")
            .first()
        )

    def _run_loop(
        self,
        script_path: str,
        headless: bool,
        sleep_seconds: int,
    ) -> None:
        """Continuously poll and process queued runs until interrupted."""
        import signal
        import sys

        def _signal_handler(signum, frame):
            self.stdout.write("\nReceived signal, shutting down worker gracefully...")
            sys.exit(0)

        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)

        self.stdout.write(
            self.style.SUCCESS(
                f"Worker started in continuous mode (sleep={sleep_seconds}s)."
            )
        )

        while True:
            try:
                # Recover gracefully from dropped/terminated DB connections
                # (e.g. postgres restart during long-running worker).
                close_old_connections()
                runs = IngestionRun.objects.filter(status="queued")
                count = runs.count()
            except (OperationalError, ProgrammingError) as exc:
                self.stderr.write(
                    self.style.WARNING(
                        f"[{timezone.now():%H:%M:%S}] Worker startup check failed "
                        f"({exc.__class__.__name__}): {exc}. "
                        f"Retrying in {sleep_seconds}s..."
                    )
                )
                close_old_connections()
                time.sleep(sleep_seconds)
                continue

            if count == 0:
                self.stdout.write(
                    f"[{timezone.now():%H:%M:%S}] No queued runs, sleeping {sleep_seconds}s..."
                )
                time.sleep(sleep_seconds)
                continue

            self.stdout.write(
                f"[{timezone.now():%H:%M:%S}] Found {count} queued run(s), processing..."
            )
            # Claim and process runs atomically (safe for multiple workers)
            while True:
                with transaction.atomic():
                    run = self._claim_eligible_run()
                    if run is None:
                        break
                    run.status = "running"
                    run.save(update_fields=["status"])
                self._process_run(
                    run, script_path=script_path, headless=headless
                )

    def _process_once(self, script_path: str, headless: bool) -> None:
        """Process all queued runs once and exit (original behavior)."""
        runs = IngestionRun.objects.filter(status="queued")
        count = runs.count()

        if count == 0:
            self.stdout.write("No queued runs to process.")
            return

        self.stdout.write(f"Processing {count} queued run(s)...")

        # Claim and process runs atomically (safe for multiple workers)
        while True:
            with transaction.atomic():
                run = self._claim_eligible_run()
                if run is None:
                    break
                run.status = "running"
                run.save(update_fields=["status"])
            self._process_run(run, script_path=script_path, headless=headless)

        self.stdout.write(self.style.SUCCESS("Done."))

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_failure_reason(exc: Exception) -> tuple[str, bool]:
        """Classify an exception into normalized failure taxonomy.

        Delegates to the shared
        :func:`apps.ingestion.run_lifecycle.classify_failure_reason` so the
        current and persistent-session workers cannot drift apart. See
        PSW-S17.

        Returns:
            (failure_reason, timed_out)
        """
        from apps.ingestion.run_lifecycle import classify_failure_reason

        return classify_failure_reason(exc)

    @staticmethod
    def _record_stage(
        run: IngestionRun,
        stage_name: str,
        status: str,
        started_at,
        finished_at=None,
        details_json=None,
    ):
        """Persist a stage metric record for the given run.

        Args:
            run: The IngestionRun instance.
            stage_name: Stage identifier (e.g. 'admissions_capture').
            status: One of 'succeeded', 'failed', 'skipped'.
            started_at: Datetime when the stage started.
            finished_at: Datetime when the stage finished (defaults to now).
            details_json: Optional dict with stage-level context.
        """
        from apps.ingestion.models import IngestionRunStageMetric

        IngestionRunStageMetric.objects.create(
            run=run,
            stage_name=stage_name,
            started_at=started_at,
            finished_at=finished_at or timezone.now(),
            status=status,
            details_json=details_json or {},
        )

    @staticmethod
    def _stage_error_details(exc: Exception) -> dict:
        """Build normalized stage-level error details payload.

        PSW-S17 R4 (second corrective closure): typed domain exceptions
        carry sanitized constant messages and keep their class name for
        diagnostics; unexpected exceptions are replaced with stable
        category-specific text and label so no arbitrary ``str(exc)`` or
        unsafe class name reaches stage details.
        """
        from apps.ingestion.run_lifecycle import (
            classify_failure_reason,
            safe_error_message,
            safe_error_type,
        )

        reason, _ = classify_failure_reason(exc)
        return {
            "error_type": safe_error_type(exc, reason),
            "error_message": safe_error_message(exc, reason),
        }

    def _mark_run_failed(self, run: IngestionRun, exc: Exception) -> None:
        """Transition run to failed with retry logic.

        CQM-S3: On failure, if attempts remain, requeue with backoff.
        Otherwise mark as terminally failed.

        Note: attempt_count was already incremented in _process_run.
        """
        failure_reason, timed_out = self._classify_failure_reason(exc)
        now = timezone.now()

        # PSW-S17 R4 (final closure): strict normalized error_message
        # derived solely from the failure category constant. No str(exc)
        # is persisted for any exception class.
        from apps.ingestion.run_lifecycle import (
            safe_error_message,
            should_retry_failure_reason,
        )

        safe_msg = safe_error_message(exc, failure_reason)
        # FX-S1: deterministic payload failures (invalid_payload) must not
        # burn retry attempts — they cannot heal with a retry. The decision
        # lives in the shared run_lifecycle policy, never inline here.
        retryable = should_retry_failure_reason(failure_reason)

        # Update the existing attempt record (created in _process_run)
        attempt = (
            IngestionRunAttempt.objects
            .filter(run=run)
            .order_by("-attempt_number")
            .first()
        )
        if attempt is not None:
            attempt.finished_at = now
            attempt.status = "failed"
            attempt.failure_reason = failure_reason
            attempt.timed_out = timed_out
            attempt.error_message = safe_msg
            attempt.save(
                update_fields=[
                    "finished_at",
                    "status",
                    "failure_reason",
                    "timed_out",
                    "error_message",
                ]
            )

        if run.attempt_count < run.max_attempts and retryable:
            # Requeue with backoff (CQM-S3: 60s fixed)
            run.status = "queued"
            run.next_retry_at = now + timedelta(seconds=60)
            run.failure_reason = failure_reason
            run.timed_out = timed_out
            run.error_message = safe_msg
            run.save(
                update_fields=[
                    "status",
                    "next_retry_at",
                    "failure_reason",
                    "timed_out",
                    "error_message",
                ]
            )
            self.stdout.write(
                f"  Run #{run.pk} failed (attempt {run.attempt_count}/"
                f"{run.max_attempts}), requeued at {run.next_retry_at}"
            )
        else:
            # Terminal failure — no more retries
            run.status = "failed"
            run.error_message = safe_msg
            run.finished_at = now
            run.failure_reason = failure_reason
            run.timed_out = timed_out
            run.next_retry_at = None
            run.save(
                update_fields=[
                    "status",
                    "error_message",
                    "finished_at",
                    "failure_reason",
                    "timed_out",
                    "next_retry_at",
                ]
            )

            # CQM-S4 / PSW-S17: Record final failure for operational
            # analysis. Delegated to the shared
            # :func:`apps.ingestion.run_lifecycle.record_final_run_failure`
            # so the current and persistent-session workers create the row
            # under the same conditions and with the same fields.
            from apps.ingestion.run_lifecycle import record_final_run_failure

            record_final_run_failure(run)

            # CQM-S4: Attempt to close batch after terminal failure
            self._try_close_batch(run.batch)

            if retryable:
                self.stderr.write(
                    f"  Run #{run.pk} failed permanently "
                    f"(attempt {run.attempt_count}/{run.max_attempts}, "
                    f"reason={failure_reason})"
                )
            else:
                # FX-S1: deterministic fail-fast log — aggregate-only (run
                # label + reason), distinct from the requeue line, no
                # str(exc) and no identifiers.
                self.stderr.write(
                    f"  Run #{run.pk} failed deterministically "
                    f"(reason={failure_reason}), fail-fast"
                )

    def _process_run(
        self,
        run: IngestionRun,
        *,
        script_path: str,
        headless: bool,
    ) -> None:
        """Process a single IngestionRun through its full lifecycle.

        Dispatches to admissions-only or full-sync based on intent.
        Heartbeat is refreshed via WorkerHeartbeat context manager
        while the run is being processed.
        """
        params = run.parameters_json or {}
        intent = params.get("intent", "") or run.intent

        # Step 0: Transition to running + record attempt start (CQM-S3)
        run.status = "running"
        run.attempt_count += 1
        if run.processing_started_at is None:
            run.processing_started_at = timezone.now()
        # IWBO-S1: Record/update worker label for operational observability.
        # Always update so retries reflect the actual worker that processed.
        run.worker_label = self._resolve_worker_label()
        run.save(update_fields=["status", "attempt_count", "processing_started_at", "worker_label"])

        # Persist attempt start record
        IngestionRunAttempt.objects.create(
            run=run,
            attempt_number=run.attempt_count,
        )

        # SIRS-S1: Start heartbeat while processing.
        # The heartbeat thread will refresh worker_heartbeat_at every 60s
        # and stops automatically when the context exits.
        with WorkerHeartbeat(run, interval_seconds=60):
            if intent == "admissions_only":
                self._process_admissions_only(
                    run=run,
                    script_path=script_path,
                    headless=headless,
                )
            elif intent == "demographics_only":
                self._process_demographics_only(run=run)
            else:
                self._process_full_sync(
                    run=run,
                    script_path=script_path,
                    headless=headless,
                )

    # ------------------------------------------------------------------
    # Admissions-only processing (AFMF-S2)
    # ------------------------------------------------------------------

    def _process_admissions_only(
        self,
        run: IngestionRun,
        *,
        script_path: str,
        headless: bool,
    ) -> None:
        """Process admissions-only run: capture snapshot, no evolution extraction.

        PFIF-S2/S2R: only batch-bound captures request the optional encounter
        sidecar (ONE subprocess serves admissions + encounters); the flag is
        decided from ``run.batch_id`` BEFORE the subprocess starts, so a
        standalone capture keeps the historical admissions-only behavior. A
        batch-bound empty capture applies the SAME decision and stage codes
        as the persistent worker (PFIF-S1): only a confirmed recent encounter
        (today/yesterday) accepts the empty capture; boundary/stale/none keep
        the existing fail-closed path. Full-sync captures never trigger the
        fallback nor the sidecar.
        """
        params = run.parameters_json or {}
        patient_record = params.get("patient_record", "")

        extractor = PlaywrightEvolutionExtractor(
            script_path=script_path,
            headless=headless,
        )

        adm_stage_start = timezone.now()
        try:
            patient, adm_metrics = self._capture_admissions(
                run=run,
                extractor=extractor,
                patient_record=patient_record,
                start_date="",
                end_date="",
                # PFIF-S2R R3: sidecar is batch-bound — decided BEFORE the
                # subprocess starts. Standalone captures never request it;
                # full-sync keeps its own untouched default.
                include_encounter_sidecar=run.batch_id is not None,
            )
        except EmptyAdmissionsSnapshotError as exc:
            # PFIF-S2 R3: same entry point and guard as the persistent worker
            # (PFIF-S1) — only this batch-bound empty branch may consult the
            # encounter evidence, exactly once.
            if run.batch_id is not None:
                outcome = self._run_encounter_fallback(
                    run, extractor, adm_stage_start
                )
                if outcome is not _EncounterFallbackOutcome.NOT_RECENT:
                    # RECOGNIZED: run already finalized as succeeded with
                    # zero clinical effects. FAILED: run already finalized
                    # through the existing typed failure path.
                    return
            self._record_stage(
                run=run,
                stage_name="admissions_capture",
                status="failed",
                started_at=adm_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(
                f"  Run #{run.pk} failed during admissions capture "
                f"(reason={self._classify_failure_reason(exc)[0]})"
            )
            return
        except Exception as exc:
            self._record_stage(
                run=run,
                stage_name="admissions_capture",
                status="failed",
                started_at=adm_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(
                f"  Run #{run.pk} failed during admissions capture "
                f"(reason={self._classify_failure_reason(exc)[0]})"
            )
            return

        self._record_stage(
            run=run,
            stage_name="admissions_capture",
            status="succeeded",
            started_at=adm_stage_start,
            details_json=admissions_capture_stage_details(adm_metrics),
        )

        # Admissions-only: persist metrics and succeed, no gap planning
        run.admissions_seen = adm_metrics["seen"]
        run.admissions_created = adm_metrics["created"]
        run.admissions_updated = adm_metrics["updated"]
        run.events_processed = 0
        run.events_created = 0
        run.events_skipped = 0
        run.events_revised = 0
        run.status = "succeeded"
        run.finished_at = timezone.now()
        run.failure_reason = ""
        run.timed_out = False
        run.save()

        # Mark attempt as succeeded (CQM-S3)
        self._mark_latest_attempt_succeeded(run)

        # Auto-enqueue demographics for standalone runs only (RPAP-S3): the
        # census/recovery batch already owns the single demographics_only run
        # for each of its patients, so a batch-bound admissions run must not
        # create a second one. Standalone follow-ups stay detached (batch=None)
        # so they never interfere with batch closure.
        if patient is not None and run.batch_id is None:
            demo_run = queue_demographics_only_run(
                patient_record=patient.patient_source_key,
                batch=None,
            )
            self.stdout.write(
                f"  Auto-enqueued demographics_only run #{demo_run.pk} "
                f"for patient {patient.patient_source_key}"
            )

        # Auto-enqueue full_sync for the most recent admission
        if patient is not None:
            full_sync_run = self._enqueue_most_recent_full_sync(
                patient,
                batch=run.batch,
            )
            if full_sync_run:
                self.stdout.write(
                    f"  Auto-enqueued full_sync run #{full_sync_run.pk} "
                    f"for most recent admission"
                )

        # CQM-S4: Attempt to close batch after run success
        self._try_close_batch(run.batch)

        self.stdout.write(
            f"  Run #{run.pk} admissions-only succeeded "
            f"(admissions_seen={adm_metrics['seen']}, "
            f"admissions_created={adm_metrics['created']}, "
            f"admissions_updated={adm_metrics['updated']})"
        )

    # ------------------------------------------------------------------
    # Encounter fallback (PFIF-S2): parity with the persistent worker
    # ------------------------------------------------------------------

    def _run_encounter_fallback(
        self,
        run: IngestionRun,
        extractor: PlaywrightEvolutionExtractor,
        stage_start: Any,
    ) -> _EncounterFallbackOutcome:
        """Consult the captured encounter evidence once after a batch-bound
        empty capture.

        Eligibility was already established by the caller: this runs only
        inside the ``EmptyAdmissionsSnapshotError`` branch of
        ``_process_admissions_only`` for a run with ``batch_id`` set. The
        evidence comes from the SAME subprocess artifacts already captured
        for this job — no second browser/login/subprocess (PFIF-S2 R3).

        - ``RECOGNIZED``: recent encounter proven — the run is finalized as
          succeeded with zero clinical effects (no persist, no follow-up).
        - ``FAILED``: extraction failure — the run is finalized through the
          existing typed error/retry path.
        - ``NOT_RECENT``: boundary/stale/none evidence — the caller keeps
          the existing fail-closed path.
        """
        params = run.parameters_json or {}
        patient_record = params.get("patient_record", "")
        try:
            flow = extractor.get_patient_flow_snapshot(
                patient_record=patient_record,
                today=timezone.localdate(),
                timeout=DEFAULT_ADMISSION_TIMEOUT_SECONDS,
            )
            recognized = (
                isinstance(flow, PatientFlowSnapshot)
                and flow.encounter_recency is EncounterRecency.RECENT_CONFIRMED
                and flow.is_empty
            )
        except Exception as exc:
            # Extraction failure keeps the existing fail-closed path: typed
            # error, retry taxonomy (parity with PFIF-S1).
            self._record_stage(
                run=run,
                stage_name="admissions_capture",
                status="failed",
                started_at=stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(
                f"  Run #{run.pk} failed during encounter fallback "
                f"(reason={self._classify_failure_reason(exc)[0]})"
            )
            return _EncounterFallbackOutcome.FAILED

        if not recognized:
            # Boundary/stale/none: never accepted.
            return _EncounterFallbackOutcome.NOT_RECENT

        self._finalize_recent_encounter_run(run, stage_start)
        return _EncounterFallbackOutcome.RECOGNIZED

    def _finalize_recent_encounter_run(
        self, run: IngestionRun, stage_start: Any
    ) -> None:
        """Close a recognized recent-encounter run without clinical effects.

        PFIF-S2 R3/D4 (same codes as the persistent worker): run/attempt
        succeed with every clinical counter at zero; no
        ``persist_admissions_snapshot`` call, no Patient/Admission, no
        full-sync/demographics follow-up. Stage metrics record only the
        closed outcome/recency enums — never a date or identifier. Batch
        closure follows the canonical path so the batch can drain.
        """
        self._record_stage(
            run=run,
            stage_name="admissions_capture",
            status="succeeded",
            started_at=stage_start,
        )
        self._record_stage(
            run=run,
            stage_name="encounter_fallback",
            status="succeeded",
            started_at=stage_start,
            details_json={
                "outcome": OUTCOME_RECENT_ENCOUNTER_WITHOUT_ADMISSION,
                "recency": EncounterRecency.RECENT_CONFIRMED.value,
            },
        )

        run.admissions_seen = 0
        run.admissions_created = 0
        run.admissions_updated = 0
        run.events_processed = 0
        run.events_created = 0
        run.events_skipped = 0
        run.events_revised = 0
        run.status = "succeeded"
        run.finished_at = timezone.now()
        run.failure_reason = ""
        run.timed_out = False
        run.save()

        self._mark_latest_attempt_succeeded(run)

        # No persist_admissions_snapshot / follow-up enqueue: a recognized
        # recent encounter must have zero clinical effect. Only the canonical
        # batch closure runs so the batch can drain.
        self._try_close_batch(run.batch)

        self.stdout.write(
            f"  Run #{run.pk} admissions-only succeeded "
            f"(recognized recent encounter without admission, "
            f"admissions_seen=0)"
        )

    # ------------------------------------------------------------------
    # Demographics-only processing (DI-1)
    # ------------------------------------------------------------------

    def _process_demographics_only(
        self,
        run: IngestionRun,
    ) -> None:
        """Process demographics-only run: extract and persist patient demographics.

        Executes the demographics Playwright script as a subprocess,
        reads the JSON output, and calls upsert_patient_demographics().
        """
        import json
        import sys
        import tempfile

        from apps.ingestion.extractors.subprocess_utils import (
            SubprocessTimeoutError,
            run_subprocess,
        )
        from apps.ingestion.services import upsert_patient_demographics

        params = run.parameters_json or {}
        patient_record = params.get("patient_record", "")

        if not patient_record:
            self._mark_run_failed(
                run, ValueError("Missing patient_record in parameters")
            )
            return

        # Stage: demographics_extraction (subprocess)
        ext_stage_start = timezone.now()

        with tempfile.TemporaryDirectory() as tmpdir:
            json_output_path = Path(tmpdir) / "demographics_output.json"

            cmd = [
                sys.executable,
                DEMOGRAPHICS_SCRIPT_PATH,
                "--patient-record", patient_record,
                "--headless",
                "--json-output", str(json_output_path),
            ]

            try:
                result = run_subprocess(
                    cmd,
                    timeout=300,  # 5 minutes max for single-patient extraction
                )
            except SubprocessTimeoutError as exc:
                self._record_stage(
                    run=run,
                    stage_name="demographics_extraction",
                    status="failed",
                    started_at=ext_stage_start,
                    details_json=self._stage_error_details(exc),
                )
                self._mark_run_failed(run, exc)
                return
            except Exception as exc:
                self._record_stage(
                    run=run,
                    stage_name="demographics_extraction",
                    status="failed",
                    started_at=ext_stage_start,
                    details_json=self._stage_error_details(exc),
                )
                self._mark_run_failed(run, exc)
                return

            if result.returncode != 0:
                err_msg = f"Exit code {result.returncode}: {result.stderr[:500]}"
                self._record_stage(
                    run=run,
                    stage_name="demographics_extraction",
                    status="failed",
                    started_at=ext_stage_start,
                    details_json={"returncode": result.returncode},
                )
                self._mark_run_failed(run, RuntimeError(err_msg))
                return

            # Stage: demographics_extraction succeeded
            self._record_stage(
                run=run,
                stage_name="demographics_extraction",
                status="succeeded",
                started_at=ext_stage_start,
            )

            # Read JSON output
            if not json_output_path.exists():
                self._mark_run_failed(
                    run,
                    ValueError(f"JSON output not found at {json_output_path}"),
                )
                return

            try:
                demographics_data = json.loads(
                    json_output_path.read_text(encoding="utf-8")
                )
            except json.JSONDecodeError as exc:
                self._mark_run_failed(run, exc)
                return

        # Stage: demographics_persistence (upsert)
        persist_stage_start = timezone.now()
        try:
            patient = upsert_patient_demographics(
                patient_source_key=patient_record,
                source_system="tasy",
                demographics=demographics_data,
                run=run,
            )
        except Exception as exc:
            self._record_stage(
                run=run,
                stage_name="demographics_persistence",
                status="failed",
                started_at=persist_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            return

        self._record_stage(
            run=run,
            stage_name="demographics_persistence",
            status="succeeded",
            started_at=persist_stage_start,
        )

        # Count how many fields were populated (non-empty after upsert)
        fields_populated = sum(
            1
            for field_name in [
                "name", "social_name", "date_of_birth", "gender",
                "gender_identity", "mother_name", "father_name",
                "race_color", "birthplace", "nationality",
                "marital_status", "education_level", "profession",
                "cns", "cpf", "phone_home", "phone_cellular",
                "phone_contact", "street", "address_number",
                "address_complement", "neighborhood", "city",
                "state", "postal_code",
            ]
            if getattr(patient, field_name, None)
        )

        # Success
        run.status = "succeeded"
        run.finished_at = timezone.now()
        run.failure_reason = ""
        run.timed_out = False
        # Store demographics metrics in parameters_json
        run.parameters_json = {
            **params,
            "demographics_fields_extracted": fields_populated,
        }
        run.save()

        # Mark attempt as succeeded (CQM-S3)
        self._mark_latest_attempt_succeeded(run)

        # CQM-S4: Attempt to close batch after run success
        self._try_close_batch(run.batch)

        self.stdout.write(
            f"  Run #{run.pk} demographics_only succeeded "
            f"(fields_populated={fields_populated})"
        )

    # ------------------------------------------------------------------
    # Full-sync processing (legacy)
    # ------------------------------------------------------------------

    def _process_full_sync(
        self,
        run: IngestionRun,
        *,
        script_path: str,
        headless: bool,
    ) -> None:
        """Process full-sync run: admissions + gap planning + evolution extraction.

        Uses cache-first gap planning: only extracts date-ranges where
        no events exist yet for the patient.

        Slice S3 worker lifecycle:
        1. Capture admissions snapshot (fails run if error).
        2. Plan extraction windows (cache-first).
        3. If full coverage: succeed with zero events.
        4. Extract evolutions for gap windows.
        5. Ingest evolutions (deterministic admission resolution).
        6. Transition to 'succeeded' with metrics.
        7. On any failure after admissions: preserve admissions + fail run.
        """
        params = run.parameters_json or {}
        patient_record = params.get("patient_record", "")
        start_date = params.get("start_date", "")
        end_date = params.get("end_date", "")

        extractor = PlaywrightEvolutionExtractor(
            script_path=script_path,
            headless=headless,
        )

        # ------------------------------------------------------------------
        # Step 1: Capture admissions snapshot (mandatory — fail-fast)
        # ------------------------------------------------------------------
        adm_stage_start = timezone.now()
        try:
            patient, adm_metrics = self._capture_admissions(
                run=run,
                extractor=extractor,
                patient_record=patient_record,
                start_date=start_date,
                end_date=end_date,
            )
        except Exception as exc:
            self._record_stage(
                run=run,
                stage_name="admissions_capture",
                status="failed",
                started_at=adm_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(
                f"  Run #{run.pk} failed during admissions capture "
                f"(reason={self._classify_failure_reason(exc)[0]})"
            )
            return

        self._record_stage(
            run=run,
            stage_name="admissions_capture",
            status="succeeded",
            started_at=adm_stage_start,
            details_json=admissions_capture_stage_details(adm_metrics),
        )

        # ------------------------------------------------------------------
        # Step 2: Plan extraction windows (cache-first)
        # ------------------------------------------------------------------
        gap_stage_start = timezone.now()
        try:
            plan = plan_extraction_windows(
                patient_source_key=patient_record,
                source_system="tasy",
                start_date=start_date,
                end_date=end_date,
            )
        except Exception as exc:
            self._record_stage(
                run=run,
                stage_name="gap_planning",
                status="failed",
                started_at=gap_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(f"  Run #{run.pk} failed during gap planning "
                              f"(reason={self._classify_failure_reason(exc)[0]})")
            return

        run.gaps_json = plan["gaps"]
        self._record_stage(
            run=run,
            stage_name="gap_planning",
            status="succeeded",
            started_at=gap_stage_start,
        )

        if plan["skip_extraction"]:
            # Full coverage — evolution_extraction skipped
            self._record_stage(
                run=run,
                stage_name="evolution_extraction",
                status="skipped",
                started_at=timezone.now(),
            )
            # Full coverage — nothing to extract
            run.admissions_seen = adm_metrics["seen"]
            run.admissions_created = adm_metrics["created"]
            run.admissions_updated = adm_metrics["updated"]
            run.events_processed = 0
            run.events_created = 0
            run.events_skipped = 0
            run.events_revised = 0
            run.status = "succeeded"
            run.finished_at = timezone.now()
            run.failure_reason = ""
            run.timed_out = False
            run.save()

            # Mark attempt as succeeded (CQM-S3)
            self._mark_latest_attempt_succeeded(run)

            # CQM-S4: Attempt to close batch after run success
            self._try_close_batch(run.batch)

            self.stdout.write(
                f"  Run #{run.pk} skipped extraction (full coverage)."
            )
            return

        # ------------------------------------------------------------------
        # Step 3: Extract evolutions for each gap window
        # ------------------------------------------------------------------
        ev_stage_start = timezone.now()
        all_evolutions: list[dict] = []
        try:
            for window in plan["windows"]:
                evolutions = extractor.extract_evolutions(
                    patient_record=patient_record,
                    start_date=window["start_date"],
                    end_date=window["end_date"],
                )
                all_evolutions.extend(evolutions)
        except Exception as exc:
            # Admissions were captured — preserve them, fail the run
            self._record_stage(
                run=run,
                stage_name="evolution_extraction",
                status="failed",
                started_at=ev_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(f"  Run #{run.pk} failed during evolution extraction "
                              f"(reason={self._classify_failure_reason(exc)[0]})")
            return
        self._record_stage(
            run=run,
            stage_name="evolution_extraction",
            status="succeeded",
            started_at=ev_stage_start,
        )

        # ------------------------------------------------------------------
        # Step 4: Ingest evolutions (deterministic admission resolution)
        # ------------------------------------------------------------------
        ingest_stage_start = timezone.now()
        try:
            ev_created, ev_skipped, ev_revised = self._ingest_evolutions(
                all_evolutions, run, patient=patient
            )
        except Exception as exc:
            self._record_stage(
                run=run,
                stage_name="ingestion_persistence",
                status="failed",
                started_at=ingest_stage_start,
                details_json=self._stage_error_details(exc),
            )
            self._mark_run_failed(run, exc)
            self.stderr.write(f"  Run #{run.pk} failed during ingestion persistence "
                              f"(reason={self._classify_failure_reason(exc)[0]})")
            return

        self._record_stage(
            run=run,
            stage_name="ingestion_persistence",
            status="succeeded",
            started_at=ingest_stage_start,
            details_json={
                "processed": len(all_evolutions),
                "created": ev_created,
                "skipped": ev_skipped,
                "revised": ev_revised,
            },
        )

        # Persist metrics
        run.events_processed = len(all_evolutions)
        run.events_created = ev_created
        run.events_skipped = ev_skipped
        run.events_revised = ev_revised
        run.admissions_seen = adm_metrics["seen"]
        run.admissions_created = adm_metrics["created"]
        run.admissions_updated = adm_metrics["updated"]
        run.status = "succeeded"
        run.finished_at = timezone.now()
        run.failure_reason = ""
        run.timed_out = False
        run.save()

        # Mark attempt as succeeded (CQM-S3)
        self._mark_latest_attempt_succeeded(run)

        # CQM-S4: Attempt to close batch after run success
        self._try_close_batch(run.batch)

        self.stdout.write(
            f"  Run #{run.pk} succeeded "
            f"(admissions_seen={adm_metrics['seen']}, "
            f"admissions_created={adm_metrics['created']}, "
            f"admissions_updated={adm_metrics['updated']}, "
            f"gaps={len(plan['windows'])}, "
            f"processed={len(all_evolutions)}, "
            f"created={ev_created}, "
            f"skipped={ev_skipped}, "
            f"revised={ev_revised})"
        )

    # ------------------------------------------------------------------
    # Slice S3: Admission capture step
    # ------------------------------------------------------------------

    def _capture_admissions(
        self,
        *,
        run: IngestionRun,
        extractor: PlaywrightEvolutionExtractor,
        patient_record: str,
        start_date: str,
        end_date: str,
        include_encounter_sidecar: bool = False,
    ) -> tuple:
        """Capture admissions snapshot for the patient.

        This step is mandatory — any extraction error results in run.failed.
        Admissions are persisted before evolutions to enable preservation
        semantics when evolutions fail later.

        Returns:
            Tuple of (patient, adm_metrics) where adm_metrics is
            dict with keys: seen, created, updated, ambiguous.

        Side-effects:
            - Creates/updates Patient and Admission records.
            - Propagates extractor errors to caller.
            - Syncs ward/bed from latest census data onto active admissions.
        """
        # Persistence is delegated to the shared
        # ``persist_admissions_snapshot`` service so the current and
        # persistent-session workers share one canonical persistence path
        # (Patient/Admission rows, ward/bed backfill, database-derived
        # counters). Source extraction (the extractor call) stays here.
        from apps.ingestion.services import persist_admissions_snapshot

        # For admissions-only runs with no date range, use a wide default
        snap_start = start_date or "2000-01-01"
        snap_end = end_date or timezone.now().strftime("%Y-%m-%d")
        admissions_snapshot = extractor.get_admission_snapshot(
            patient_record=patient_record,
            start_date=snap_start,
            end_date=snap_end,
            timeout=120,
            include_encounter_sidecar=include_encounter_sidecar,
        )

        # RPAP-S2: an empty capture linked to a census/recovery batch is an
        # invalid payload, not a success. Validate BEFORE any persistence so
        # the existing failure/retry path runs with zero clinical effects.
        ensure_nonempty_batch_admissions(run.batch_id, admissions_snapshot)

        return persist_admissions_snapshot(
            patient_source_key=patient_record,
            admissions_snapshot=admissions_snapshot,
        )

    @staticmethod
    def _backfill_admission_ward_from_census(patient) -> None:
        """Backfill ward/bed on active admissions from latest census data.

        Thin wrapper over the shared
        :func:`apps.ingestion.services.backfill_admission_ward_from_census`
        service. Kept for backward compatibility with existing call sites.
        """
        from apps.ingestion.services import backfill_admission_ward_from_census

        backfill_admission_ward_from_census(patient)

    # ------------------------------------------------------------------
    # Ingestion helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _ingest_evolutions(
        evolutions: list[dict],
        run: IngestionRun,
        patient,
    ) -> tuple[int, int, int]:
        """Ingest a list of evolution dicts, returning (created, skipped, revised).

        Delegates to the shared ``ingest_evolutions`` service. Preserves the
        exact same behavior: patient upsert, admission resolution with fallback,
        event persistence, counters, transaction boundaries, and timezone handling.

        This method remains as a thin wrapper for backward compatibility.
        """
        return shared_ingest_evolutions(evolutions, run, patient)

    # ------------------------------------------------------------------
    # CQM-S4: Batch closure
    # ------------------------------------------------------------------

    @staticmethod
    def _try_close_batch(batch: CensusExecutionBatch | None) -> None:
        """Close the batch if no queued/running runs remain."""
        try_close_batch(batch)

    # ------------------------------------------------------------------
    # Slice S5: Auto-enqueue full_sync after admissions_only
    # ------------------------------------------------------------------

    @staticmethod
    def _mark_latest_attempt_succeeded(run: IngestionRun) -> None:
        """Mark the latest attempt for this run as succeeded (CQM-S3)."""
        attempt = (
            IngestionRunAttempt.objects
            .filter(run=run)
            .order_by("-attempt_number")
            .first()
        )
        if attempt is not None:
            attempt.status = "succeeded"
            attempt.finished_at = timezone.now()
            attempt.save(update_fields=["status", "finished_at"])

    @staticmethod
    def _enqueue_most_recent_full_sync(patient, batch=None):
        """Enqueue a full_sync run for the patient's most recent admission.

        Thin wrapper over the shared
        :func:`apps.ingestion.services.enqueue_most_recent_admission_full_sync`
        service so the current and persistent-session workers share one
        follow-up rule. Returns the created ``IngestionRun`` or ``None`` if no
        admission exists.

        Backward compatibility: older callers/tests may still pass an
        ``IngestionRun`` instance instead of a ``CensusExecutionBatch``; in
        that case, inherit its batch.
        """
        from apps.ingestion.models import IngestionRun
        from apps.ingestion.services import enqueue_most_recent_admission_full_sync

        if isinstance(batch, IngestionRun):
            batch = batch.batch

        return enqueue_most_recent_admission_full_sync(patient, batch=batch)