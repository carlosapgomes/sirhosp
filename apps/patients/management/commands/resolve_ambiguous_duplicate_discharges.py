"""Operator resolution for ambiguous same-day duplicate discharges (Variants A/B).

Dry-run is the default and prints only aggregate eligible/excluded counts
with zero patient identity. ``--apply`` requires ``--limit``, ``--label``,
and ``--backup-ref``, revalidates preconditions under ``select_for_update()``,
and applies ``DischargeRecord.saida_em`` to the canonical open admission ``O``
with ``reason_code="operator_resolved_ambiguous"`` inside one shared batch
UUID reversible via ``rollback_admission_reconciliation``.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from apps.patients.backfill import (
    AmbiguousDuplicatePlan,
    BackfillError,
    apply_ambiguous_duplicate_plan,
    build_ambiguous_duplicate_plan,
)


class Command(BaseCommand):
    help = (
        "Plan (default dry-run) and, with explicit authorization flags, "
        "apply DischargeRecord.saida_em onto canonical open admissions with "
        "a same-day closed twin (Variant A pending or Variant B mirror_exit)."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Explicit dry-run mode (default; writes nothing).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply eligible items inside one reversible batch.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Positive maximum number of eligible items to include (required on --apply).",
        )
        parser.add_argument(
            "--label",
            type=str,
            default=None,
            help="Non-empty operator label recorded in batch provenance (apply).",
        )
        parser.add_argument(
            "--backup-ref",
            dest="backup_ref",
            type=str,
            default=None,
            help="Non-empty backup reference recorded in batch provenance (apply).",
        )

    def handle(self, *args, **options) -> None:
        dry_run = bool(options["dry_run"])
        apply_mode = bool(options["apply"])
        limit = options["limit"]
        label = (options["label"] or "").strip()
        backup_ref = (options["backup_ref"] or "").strip()

        if limit is not None and limit <= 0:
            raise CommandError("--limit must be a positive integer.")
        if apply_mode:
            if dry_run:
                raise CommandError("--dry-run cannot be combined with --apply.")
            if limit is None:
                raise CommandError("--apply requires a positive --limit.")
            if not label:
                raise CommandError("--apply requires a non-empty --label.")
            if not backup_ref:
                raise CommandError("--apply requires a non-empty --backup-ref.")

        plan = build_ambiguous_duplicate_plan(limit=limit)
        self._print_plan(plan, apply=apply_mode)

        if not apply_mode:
            self.stdout.write("Nothing was mutated (dry-run default).")
            return

        try:
            result = apply_ambiguous_duplicate_plan(
                plan=plan,
                label=label,
                backup_ref=backup_ref,
            )
        except BackfillError as exc:
            raise CommandError(
                f"Ambiguous duplicate resolution aborted with zero writes: {exc}"
            ) from exc

        batch_label = (
            str(result.batch_uuid) if result.batch_uuid is not None else "none"
        )
        self.stdout.write(
            f"applied batch_uuid={batch_label} items={result.items} "
            f"variant_a={result.variant_a} variant_b={result.variant_b}"
        )
        if result.items == 0:
            self.stdout.write("Nothing was mutated (no eligible items).")

    def _print_plan(self, plan: AmbiguousDuplicatePlan, *, apply: bool) -> None:
        mode = "apply" if apply else "dry-run"
        limit_label = str(plan.limit) if plan.limit is not None else "none"
        self.stdout.write(
            f"ambiguous-duplicate-discharges plan: mode={mode} "
            f"limit={limit_label} eligible={plan.eligible} "
            f"variant_a={plan.variant_a} variant_b={plan.variant_b} "
            f"bounded={len(plan.items)} excluded={plan.excluded}"
        )
        for reason, count in sorted(plan.exclusions.items()):
            self.stdout.write(f"exclusion reason={reason} count={count}")
        self.stdout.write(f"plan_items={len(plan.items)}")
