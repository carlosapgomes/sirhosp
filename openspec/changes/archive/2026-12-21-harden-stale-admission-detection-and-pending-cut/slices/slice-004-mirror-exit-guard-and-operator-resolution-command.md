# Slice 004: Mirror-exit open-twin guard and operator resolution command

## Identity

- **Slice:** 004 — Mirror-exit open-twin guard and operator resolution command
- **Change:** `harden-stale-admission-detection-and-pending-cut`
- **Task:** `../tasks.md` -> S4

## Objective

Prevent `COHORT_MIRROR_EXITS` in `apps/patients/backfill.py` from linking a pending `DischargeRecord` to a closed twin when a same-day open twin exists, formalize the bounded, dry-run-by-default, batch-UUID-reversible `resolve_ambiguous_duplicate_discharges` management command (Variants A & B), and document the legacy cleanup runbook.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-stale-admission-detection-and-pending-cut/design.md` — Section 4
- `apps/patients/backfill.py` (`_mirror_exit_candidates`, `backfill_batch_payload`, `rollback_admission_reconciliation`)
- `apps/patients/reconciliation.py` (`apply_discharge_exit`, `decide_discharge_match`)
- `tests/unit/test_backfill_mirror_exit.py`
- `tests/unit/test_admission_reconciliation_backfill.py`
- `tests/integration/test_admission_reconciliation_backfill_commands.py`

## Requirements

- **R1** `_mirror_exit_candidates()` in `apps/patients/backfill.py` excludes any `DischargeRecord` from `COHORT_MIRROR_EXITS` (counting it under `REVIEW_MIRROR_AMBIGUOUS`) when the patient has any canonical open admission (`discharge_date__isnull=True`) on the same `America/Bahia` local admission date.
- **R2** Management command `resolve_ambiguous_duplicate_discharges` (`apps/patients/management/commands/resolve_ambiguous_duplicate_discharges.py`) is dry-run by default and prints aggregate eligible/excluded counts only (zero PHI); `--apply` requires `--limit`, `--label`, and `--backup-ref`.
- **R3** On `--apply`, the command selects canonical open admissions `O` with a same-day closed twin `C` and a matching `DischargeRecord` with valid `saida_em` that is either `pending` (Variant A) or `reconciled` linked to `C` via `mirror_exit` (Variant B), revalidates preconditions under `select_for_update()`, and calls `apply_discharge_exit(..., reason_code="operator_resolved_ambiguous")` inside `backfill_batch_payload()` with one shared batch UUID.
- **R4** Batches applied by `resolve_ambiguous_duplicate_discharges` are atomically reversible via `rollback_admission_reconciliation` (leaving Variant B's `mirror_exit` `DischargeRecord` untouched as documented), and `docs/operations/reconcile-legacy-open-admissions.md` documents the bounded dry-run -> canary -> batch procedure and passes `./scripts/markdown-lint.sh`.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                                                                                              | Secondary evidence                                                                                   |
| ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| R1          | Unit test in `test_backfill_mirror_exit.py` asserting same-day open twin blocks `COHORT_MIRROR_EXITS` and increments `REVIEW_MIRROR_AMBIGUOUS`                                                                                | Existing `mirror_exits` without open twin remains eligible                                           |
| R2          | CLI/integration test verifying dry-run writes 0 rows, outputs zero PHI, and `--apply` rejects missing `--limit`/`--label`/`--backup-ref`                                                                                      | `rg` check confirming no `prontuario`/`name` in command stdout/stderr                                |
| R3          | Integration tests covering Variant A (`pending` -> `reconciled` on `O`) and Variant B (`mirror_exit` on `C` -> closes `O` with `saida_em`, keeps `C` and `DischargeRecord` linkage intact), plus lock-time precondition abort | `ReconciliationEvent.reason_code == "operator_resolved_ambiguous"` and `backfill.batch_uuid` present |
| R4          | Integration test running `rollback_admission_reconciliation` on the batch UUID + `./scripts/markdown-lint.sh docs/operations/reconcile-legacy-open-admissions.md`                                                             | Containerized `quality-gate` and `integration`                                                       |

## Expected blast radius

```yaml
expected_files:
  - apps/patients/backfill.py
  - apps/patients/management/commands/resolve_ambiguous_duplicate_discharges.py
  - docs/operations/reconcile-legacy-open-admissions.md
  - tests/unit/test_backfill_mirror_exit.py
  - tests/unit/test_admission_reconciliation_backfill.py
  - tests/integration/test_admission_reconciliation_backfill_commands.py
out_of_scope:
  - apps/census/stale_admissions.py
  - apps/pending_items/
  - apps/services_portal/
```

Preserved behavior: Existing `COHORT_DUPLICATES`, `COHORT_DISCHARGES`, `COHORT_DEATHS`, `FIRST_APPLY_CAP`/`LATER_APPLY_CAP`, and `rollback_admission_reconciliation` semantics remain intact.

## Failing-before plan

- **Surface:** TDD (`pytest`) + CLI integration
- **Target:** `uv run pytest -q tests/unit/test_backfill_mirror_exit.py tests/unit/test_admission_reconciliation_backfill.py tests/integration/test_admission_reconciliation_backfill_commands.py`
- **Expected failure:** `test_backfill_mirror_exit.py` currently allows `mirror_exits` when an open twin exists on the same local date, and `resolve_ambiguous_duplicate_discharges` command does not exist yet.

## Implementation constraints

- Use `apply_discharge_exit()` under row locks; never write `Admission.discharge_date` directly.
- Runbook markdown MUST pass `./scripts/markdown-lint.sh` without `markdownlint-disable`.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_backfill_mirror_exit.py tests/unit/test_admission_reconciliation_backfill.py tests/integration/test_admission_reconciliation_backfill_commands.py`
- **Markdown:** `./scripts/markdown-lint.sh docs/operations/reconcile-legacy-open-admissions.md`
- **Project gates:** `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` per `AGENTS.md`.
- **Runtime / UI verification:** CLI command execution in integration tests.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 pass with executable test evidence, markdown lint exits `0`, and containerized `quality-gate` + `integration` pass.
- [ ] `BLOCKED_NEEDS_DECISION` if any Variant A/B precondition or rollback invariant conflicts with `admission-reconciliation-backfill`.
