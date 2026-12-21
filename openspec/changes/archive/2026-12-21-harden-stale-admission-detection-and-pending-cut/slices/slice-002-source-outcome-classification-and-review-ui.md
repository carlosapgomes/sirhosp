# Slice 002: Source outcome classification and review UI visibility

## Identity

- **Slice:** 002 — Source outcome classification and review UI visibility
- **Change:** `harden-stale-admission-detection-and-pending-cut`
- **Task:** `../tasks.md` -> S2

## Objective

Record structural `matched_admission_ids` (internal PKs only, zero PHI) on `admissions_only` captures, classify missing-from-source vs open-in-source in `evaluate_and_enqueue_stale_admission_cases()`, and expose `suspicion_kind` and the new outcome labels in the reconciliation review queue, CSV export, and `pipeline_health.py`.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-stale-admission-detection-and-pending-cut/design.md` — Section 2
- `apps/ingestion/services.py` (`upsert_admission_snapshot`, `persist_admissions_snapshot`)
- `apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py` (`_process_admissions_only`)
- `apps/census/stale_admissions.py` (`evaluate_and_enqueue_stale_admission_cases`)
- `apps/services_portal/views.py` (`_reconciliation_queue_rows`, CSV export, status/filter labels)
- `apps/ingestion/pipeline_health.py`
- `tests/unit/test_ingestion_pipeline_health.py`
- `tests/integration/test_reconciliation_review_http.py`
- `tests/integration/test_reconciliation_health_commands.py`

## Requirements

- **R1** `upsert_admission_snapshot()` and `persist_admissions_snapshot()` include `"matched_admission_ids": list[int]` (sorted unique canonical `Admission.pk` values created or matched during the snapshot, zero PHI).
- **R2** When `admissions_capture` succeeds in `_process_admissions_only()` (and equivalent worker path if shared), `details_json` stores `{"matched_admission_ids": [...]}` (only internal integer PKs; no patient name, record number, or clinical text).
- **R3** In `evaluate_and_enqueue_stale_admission_cases()`, when a `succeeded` `last_enqueued_run` has `admissions_capture` `details_json.get("matched_admission_ids")` as a `list`:
  - If `case.admission_id not in matched_admission_ids`, set `last_enqueue_outcome = StaleAdmissionCase.EnqueueOutcome.MISSING_FROM_SOURCE` (24h cooldown, never touching `Admission.discharge_date`).
  - Otherwise (or when `matched_admission_ids` is absent), set `CONCLUSIVE_NO_EXIT`.
- **R4** `apps/services_portal/views.py` (review queue, filters, and ephemeral CSV export), its review template, and `apps/ingestion/pipeline_health.py` expose `suspicion_kind` and distinct Portuguese sentence-case labels for `conclusive_no_exit` (_"Aberta na fonte (AGHU)"_) vs `missing_from_source` (_"Ausente na fonte (possível estorno)"_) without leaking PHI in logs or aggregate health outputs.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                             | Secondary evidence                                                                         |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| R1          | Unit tests verifying `matched_admission_ids` returned by `upsert_admission_snapshot` / `persist_admissions_snapshot`                         | Zero-PHI check on returned dict keys                                                       |
| R2          | Worker/stage-metric test asserting `details_json["matched_admission_ids"]` contains only `int` PKs                                           | `rg` check confirming no `patient_record` or `nome` in `admissions_capture` `details_json` |
| R3          | Unit tests in `test_stale_admission_detection.py` for `MISSING_FROM_SOURCE` vs `CONCLUSIVE_NO_EXIT` and 24h cooldown                         | Legacy run without `matched_admission_ids` falls back to `CONCLUSIVE_NO_EXIT`              |
| R4          | Integration tests in `test_reconciliation_review_http.py`, `test_reconciliation_health_commands.py`, and `test_ingestion_pipeline_health.py` | Permission-denied test for unauthorized users remains green                                |

## Expected blast radius

```yaml
expected_files:
  - apps/ingestion/services.py
  - apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py
  - apps/ingestion/management/commands/process_ingestion_runs.py
  - apps/census/stale_admissions.py
  - apps/ingestion/pipeline_health.py
  - apps/services_portal/views.py
  - apps/services_portal/templates/services_portal/reconciliation_review.html
  - tests/unit/test_stale_admission_detection.py
  - tests/unit/test_ingestion_pipeline_health.py
  - tests/integration/test_reconciliation_review_http.py
  - tests/integration/test_reconciliation_health_commands.py
out_of_scope:
  - apps/pending_items/
  - apps/patients/backfill.py
  - apps/ingestion/patient_flow_findings.py
```

Preserved behavior: Permission protection (`review_reconciliation_cases`), ephemeral CSV streaming, aggregate-safe `pipeline_health` output, and fail-closed `Admission.discharge_date` immutability.

## Failing-before plan

- **Surface:** TDD (`pytest`) + HTTP integration
- **Target:** `uv run pytest -q tests/unit/test_stale_admission_detection.py tests/unit/test_ingestion_pipeline_health.py tests/integration/test_reconciliation_review_http.py tests/integration/test_reconciliation_health_commands.py`
- **Expected failure:** New tests fail because `upsert_admission_snapshot` does not return `matched_admission_ids`, `evaluate_and_enqueue_stale_admission_cases()` always classifies `succeeded` runs as `conclusive_no_exit`, and review UI/CSV/health do not distinguish `missing_from_source` or `suspicion_kind`.

## Implementation constraints

- Follow `AGENTS.md §10` for all UI labels (sentence case in Portuguese, CSS tokens only, `.table-stack` preserved).
- Never log or store patient identifiers inside `IngestionRunStageMetric.details_json` or `pipeline_health` outputs.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_stale_admission_detection.py tests/unit/test_ingestion_pipeline_health.py tests/integration/test_reconciliation_review_http.py tests/integration/test_reconciliation_health_commands.py`
- **Project gates:** `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` per `AGENTS.md`.
- **Runtime / UI verification:** Verified via `test_reconciliation_review_http.py` (HTML + CSV response assertions).

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 pass with executable test evidence and containerized `quality-gate` + `integration` pass.
- [ ] `BLOCKED_NEEDS_DECISION` if any template/UI change conflicts with `prisma-visual-system` or exposes PHI outside `review_reconciliation_cases`.
