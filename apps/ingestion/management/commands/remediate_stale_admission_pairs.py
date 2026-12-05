"""Local planning for stale-admission duplicate-pair remediation (RSDP-S1).

Default and ``--dry-run`` print aggregate counts only: candidate groups,
inspected pairs (bounded by ``--limit``), eligible pairs of the simple cohort
and exclusions by constant reason. The command never logs in to the source,
writes to the database or schedules jobs; source confirmation and apply are not
available in this delivery and fail on argument parsing before any effect.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from apps.patients.stale_pair_remediation import (
    DEFAULT_INSPECTED_PAIRS,
    StalePairPlan,
    build_stale_pair_plan,
)


class Command(BaseCommand):
    help = (
        "Identify and count simple stale-admission duplicate pairs locally "
        "(default and --dry-run). Prints aggregate candidate, eligible and "
        "exclusion counts only; it never logs in to the source, writes to "
        "the database or schedules jobs. Source confirmation and apply are "
        "not available in this delivery."
    )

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
            "--limit",
            type=int,
            default=None,
            help=(
                "Maximum candidate pairs inspected locally, refused pairs "
                f"included (positive integer; defaults to {DEFAULT_INSPECTED_PAIRS}). "
                "An explicit larger value widens only this local inspection; "
                "it does not enable source or apply modes."
            ),
        )

    def handle(self, *args, **options) -> None:
        limit = options["limit"]
        if limit is not None and limit <= 0:
            raise CommandError("--limit must be a positive integer.")

        plan = build_stale_pair_plan(limit=limit)
        self._print_plan(plan)
        self.stdout.write("Nothing was mutated (dry-run default).")

    def _print_plan(self, plan: StalePairPlan) -> None:
        truncated = "true" if plan.truncated else "false"
        self.stdout.write(
            "stale-pair plan: mode=dry-run "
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
