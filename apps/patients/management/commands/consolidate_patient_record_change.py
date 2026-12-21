"""Operator CLI for consolidating or rolling back patient record-key changes.

Dry-run is the default and prints structural counts only (zero PHI/PII).
``--apply`` executes :func:`apps.patients.patient_merge.execute_patient_merge`
keeping ``--new-key`` and superseding ``--old-key``; ``--rollback <uuid>``
reverses an existing ``PatientMergeOperation`` atomically or fails closed on
post-merge drift.
"""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand, CommandError

from apps.census.models import PatientMovement
from apps.clinical_docs.models import ClinicalEvent
from apps.ingestion.models import IngestionRun
from apps.patients.models import (
    Admission,
    Patient,
    PatientIdentifierHistory,
    PatientMergeOperation,
    PatientSourceAlias,
)
from apps.patients.patient_merge import (
    TZ_ADMISSION_IDENTITY,
    PatientMergeError,
    PatientMergeRollbackBlocked,
    execute_patient_merge,
    rollback_patient_merge,
)


class Command(BaseCommand):
    help = (
        "Consolidate a patient record-key change (--old-key -> --new-key) with "
        "--dry-run default, --apply, or --rollback <operation_uuid>."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--old-key",
            type=str,
            default="",
            help="Superseded patient_source_key to merge and remove.",
        )
        parser.add_argument(
            "--new-key",
            type=str,
            default="",
            help="Surviving canonical patient_source_key to keep.",
        )
        parser.add_argument(
            "--source-system",
            type=str,
            default="tasy",
            help="Source system scope (default: tasy).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Explicit dry-run mode (default; writes nothing).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply the patient merge atomically.",
        )
        parser.add_argument(
            "--rollback",
            type=str,
            default="",
            help="Roll back a recorded PatientMergeOperation by UUID.",
        )

    def handle(self, *args, **options) -> None:
        dry_run = bool(options["dry_run"])
        apply_mode = bool(options["apply"])
        rollback_arg = (options["rollback"] or "").strip()
        old_key = (options["old_key"] or "").strip()
        new_key = (options["new_key"] or "").strip()
        source_system = (options["source_system"] or "tasy").strip()

        if apply_mode and dry_run:
            raise CommandError("--dry-run cannot be combined with --apply.")
        if rollback_arg:
            if apply_mode:
                raise CommandError("--rollback cannot be combined with --apply.")
            if dry_run:
                raise CommandError("--dry-run cannot be combined with --rollback.")
            self._handle_rollback(rollback_arg)
            return

        if not old_key or not new_key:
            raise CommandError(
                "Both --old-key and --new-key are required unless --rollback is used."
            )
        if old_key == new_key:
            raise CommandError("--old-key and --new-key must be distinct.")

        old_patient = Patient.objects.filter(
            source_system=source_system,
            patient_source_key=old_key,
        ).first()
        if old_patient is None:
            raise CommandError(
                f"Old patient not found for source_system={source_system}."
            )
        new_patient = Patient.objects.filter(
            source_system=source_system,
            patient_source_key=new_key,
        ).first()
        if new_patient is None:
            raise CommandError(
                f"New patient not found for source_system={source_system}."
            )

        self._print_plan(
            keep=new_patient,
            merge=old_patient,
            apply_mode=apply_mode,
        )
        if not apply_mode:
            self.stdout.write("Nothing was mutated (dry-run default).")
            return

        try:
            result = execute_patient_merge(
                keep=new_patient,
                merge=old_patient,
                trigger_kind=PatientMergeOperation.TriggerKind.MANUAL_CLI,
            )
        except PatientMergeError as exc:
            raise CommandError(f"Patient merge aborted: {exc}") from exc

        adm_uuid = (
            str(result.admission_merge_operation_uuid)
            if result.admission_merge_operation_uuid is not None
            else "none"
        )
        self.stdout.write(
            f"applied operation_uuid={result.operation_uuid} "
            f"keep_patient_id={result.keep_patient_id} "
            f"merged_patient_id={result.merged_patient_id} "
            f"admissions_moved={result.admissions_moved} "
            f"events_moved={result.events_moved} "
            f"movements_moved={result.movements_moved} "
            f"movements_deduplicated={result.movements_deduplicated} "
            f"cancelled_runs={result.cancelled_runs} "
            f"admission_merge_operation_uuid={adm_uuid}"
        )

    def _handle_rollback(self, raw_uuid: str) -> None:
        try:
            op_uuid = uuid.UUID(raw_uuid)
        except ValueError as exc:
            raise CommandError(f"Invalid rollback UUID: {raw_uuid}") from exc

        try:
            result = rollback_patient_merge(op_uuid)
        except (PatientMergeOperation.DoesNotExist, PatientMergeRollbackBlocked) as exc:
            raise CommandError(f"Patient merge rollback aborted: {exc}") from exc

        self.stdout.write(
            f"rolled_back operation_uuid={result.operation_uuid} "
            f"keep_patient_id={result.keep_patient_id} "
            f"restored_patient_id={result.restored_patient_id}"
        )

    def _print_plan(
        self,
        *,
        keep: Patient,
        merge: Patient,
        apply_mode: bool,
    ) -> None:
        mode = "apply" if apply_mode else "dry-run"
        adm_count = Admission.all_objects.filter(patient=merge).count()
        event_count = ClinicalEvent.objects.filter(patient=merge).count()
        mv_count = PatientMovement.objects.filter(patient=merge).count()
        hist_count = PatientIdentifierHistory.objects.filter(patient=merge).count()
        alias_count = PatientSourceAlias.objects.filter(patient=merge).count()
        queued_runs = IngestionRun.objects.filter(
            status="queued",
            parameters_json__patient_record=merge.patient_source_key,
        ).count()

        keep_open = list(
            Admission.objects.filter(patient=keep, discharge_date__isnull=True)
        )
        merge_open = list(
            Admission.objects.filter(patient=merge, discharge_date__isnull=True)
        )
        same_date_adm_merge = (
            len(keep_open) == 1
            and len(merge_open) == 1
            and keep_open[0].admission_date is not None
            and merge_open[0].admission_date is not None
            and keep_open[0].admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
            == merge_open[0].admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()
        )

        self.stdout.write(
            f"consolidate-patient-record-change plan: mode={mode} "
            f"keep_patient_id={keep.pk} merge_patient_id={merge.pk} "
            f"admissions={adm_count} events={event_count} movements={mv_count} "
            f"id_history={hist_count} source_aliases={alias_count} "
            f"queued_runs={queued_runs} same_date_admission_merge={same_date_adm_merge}"
        )
