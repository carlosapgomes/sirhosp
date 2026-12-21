# Slice 002: Ingestion Queue Priority

## Identity

- **Slice:** 002 — `IngestionRun.priority` and census/worker prioritization
- **Change:** `harden-patient-record-change-continuity`
- **Task:** `../tasks.md` -> S2

## Objective

Add `IngestionRun.priority`, claim queued runs in `("-priority", "pk")` order, and prioritize occupied census patients without canonical open admissions so new inpatients and record-change candidates bypass routine census backlog.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-patient-record-change-continuity/design.md` — Decision D3
- `apps/ingestion/models.py` (`IngestionRun`)
- `apps/ingestion/services.py` (`queue_admissions_only_run`, `queue_demographics_only_run`)
- `apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py` (`_claim_eligible_run`)
- `apps/ingestion/management/commands/process_ingestion_runs.py` (claim query)
- `apps/census/services.py` (`process_census_snapshot`)

## Requirements

- **R1** Add `priority = models.SmallIntegerField(default=0, db_index=True)` to `IngestionRun` in `apps/ingestion/migrations/0008_ingestionrun_priority.py`.
- **R2** Export `PRIORITY_NORMAL = 0`, `PRIORITY_NEW_INPATIENT = 10`, and `PRIORITY_RECORD_CHANGE = 20` in `apps/ingestion/services.py`, update `queue_admissions_only_run` / `queue_demographics_only_run` to accept `priority: int = PRIORITY_NORMAL`, and upgrade priority on an already-queued run when the requested priority is higher.
- **R3** Update `_claim_eligible_run` in `process_ingestion_runs_persistent_session.py` (and the equivalent claim query in `process_ingestion_runs.py`) to order by `("-priority", "pk")`.
- **R4** Update `process_census_snapshot` in `apps/census/services.py` to compute occupied patients with zero canonical open admissions (`Admission.objects.filter(discharge_date__isnull=True)`) and enqueue them with `PRIORITY_NEW_INPATIENT`.

## Requirement to evidence matrix

| Requirement | Primary evidence                                                                                            | Secondary evidence (if needed)               |
| ----------- | ----------------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| R1          | Migration check + model field test                                                                          | `manage.py makemigrations --check --dry-run` |
| R2          | Unit tests for `queue_admissions_only_run` / `queue_demographics_only_run` priority set and upgrade         | —                                            |
| R3          | Integration/unit test proving `priority=20` is claimed before older `priority=10` and `priority=0` runs     | —                                            |
| R4          | Unit/integration test for `process_census_snapshot` assigning `PRIORITY_NEW_INPATIENT` vs `PRIORITY_NORMAL` | —                                            |

## Expected blast radius

```yaml
expected_files:
  - apps/ingestion/models.py
  - apps/ingestion/migrations/0008_ingestionrun_priority.py
  - apps/ingestion/services.py
  - apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py
  - apps/ingestion/management/commands/process_ingestion_runs.py
  - apps/census/services.py
  - tests/unit/test_ingestion_priority.py
out_of_scope:
  - apps/patients/record_change.py
  - apps/census/record_change.py
  - apps/ingestion/pipeline_health.py
```

Preserved behavior: FIFO `pk` ordering within equal priority, `next_retry_at` gating, `select_for_update(skip_locked=True)`, and `--run-id` / `--max-runs` worker controls remain unchanged.

## Failing-before plan

- **Surface:** TDD (`pytest`)
- **Target:** `tests/unit/test_ingestion_priority.py`
- **Expected failure:** `IngestionRun` lacks `priority`; `_claim_eligible_run` claims an older `priority=0` run ahead of a newly queued high-priority run.

## Implementation constraints

- Keep existing callers of `queue_admissions_only_run` / `queue_demographics_only_run` working with default `priority=PRIORITY_NORMAL`.

## Validation

- **Focused:** `./scripts/test-in-container.sh unit -k ingestion_priority`
- **Project gates:** `quality-gate`, `integration`, and `uv run lint-imports` per `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] R1–R4 demonstrated by executable RED -> GREEN tests.
- [ ] `quality-gate`, `integration`, and `uv run lint-imports` pass with zero errors.

## Escalation conditions

Stop and return `BLOCKED_NEEDS_DECISION` if `process_ingestion_runs.py` uses a non-compatible claim mechanism or if changing claim ordering breaks an existing worker contract.
