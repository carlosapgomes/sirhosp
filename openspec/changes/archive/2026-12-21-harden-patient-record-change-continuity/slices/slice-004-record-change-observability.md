# Slice 004: Record-Change Observability

## Identity

- **Slice:** 004 — Zero-PHI record-change, repeated `invalid_payload`, and mirror-latency metrics in pipeline health
- **Change:** `harden-patient-record-change-continuity`
- **Task:** `../tasks.md` -> S4

## Objective

Extend `HealthResult` returned by `evaluate_pipeline_health` in `apps/ingestion/pipeline_health.py` with a frozen `RecordChangeHealthStats` dataclass exposing aggregate, zero-PHI diagnostics for `PatientRecordChangeCase` statuses, open case count, repeated `invalid_payload` record keys (`>= 3` consecutive failures), and `new_inpatient` mirror p95 latency, and render the aggregate summary in `check_ingestion_pipeline_health`. Do not create a `collect_pipeline_health` wrapper.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-patient-record-change-continuity/design.md` — Decision D6
- `apps/ingestion/pipeline_health.py` (`evaluate_pipeline_health`, `HealthResult`, `StaleCaseBreakdownStats`, `FullSyncStats`)
- `apps/ingestion/management/commands/check_ingestion_pipeline_health.py`
- `apps/patients/models.py` (`PatientRecordChangeCase`)
- `apps/ingestion/models.py` (`IngestionRun`)

## Requirements

- **R1** Add a frozen dataclass `RecordChangeHealthStats` with default value on `HealthResult` (`record_change: RecordChangeHealthStats = RecordChangeHealthStats()`) returned by `evaluate_pipeline_health` in `apps/ingestion/pipeline_health.py` (do NOT create a `collect_pipeline_health` wrapper), exposing:
  - `by_status: tuple[tuple[str, int], ...] = ()` — `PatientRecordChangeCase` counts grouped by `status` (following `StaleCaseBreakdownStats`);
  - `open_count: int = 0` — explicit count of open `PatientRecordChangeCase` rows (`resolved_at__isnull=True`).
- **R2** Add to `RecordChangeHealthStats`:
  - `repeated_invalid_payload_records: int = 0` — count of distinct `patient_record` values with 3 or more consecutive `invalid_payload` failures on `admissions_only` in the health window;
  - `new_inpatient_mirror_latency_p95_seconds: float | None = None` — p95 of `finished_at - queued_at` for succeeded `admissions_only` runs with `priority >= PRIORITY_NEW_INPATIENT`, returning `None` when there are no samples in the window (following `FullSyncStats.failure_percent`).
    All new metrics are informational-only in this delivery and MUST NOT emit `HealthViolation` entries.
- **R3** Update `apps/ingestion/management/commands/check_ingestion_pipeline_health.py` to render the aggregated zero-PHI `RecordChangeHealthStats` summary to stdout. Both `HealthResult.record_change` and stdout output must contain only aggregate counts and durations, never `patient_record` strings or patient names.

## Requirement to evidence matrix

| Requirement | Primary evidence                                                                                                                                                                                     | Secondary evidence (if needed) |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| R1          | Unit test verifying `evaluate_pipeline_health(...).record_change` exposes `RecordChangeHealthStats` with `by_status` tuple and `open_count`, and no `collect_pipeline_health` wrapper is added       | —                              |
| R2          | Unit test verifying `repeated_invalid_payload_records` consecutive-failure threshold, `new_inpatient_mirror_latency_p95_seconds` calculation and `None` when empty, and no `HealthViolation` emitted | —                              |
| R3          | Unit test verifying `check_ingestion_pipeline_health` stdout rendering includes the aggregate summary and contains zero `patient_record` strings or patient names                                    | —                              |

## Expected blast radius

```yaml
expected_files:
  - apps/ingestion/pipeline_health.py
  - apps/ingestion/management/commands/check_ingestion_pipeline_health.py
  - tests/unit/test_pipeline_health_record_change.py
out_of_scope:
  - apps/patients/record_change.py
  - apps/census/record_change.py
  - apps/services_portal/views.py
```

Preserved behavior: Existing `HealthResult` fields, `HealthViolation` rules, exit codes, and read-only guarantees remain unchanged.

## Failing-before plan

- **Surface:** TDD (`pytest`)
- **Target:** `tests/unit/test_pipeline_health_record_change.py`
- **Expected failure:** `HealthResult` lacks `record_change` (`RecordChangeHealthStats` with `by_status`, `open_count`, `repeated_invalid_payload_records`, `new_inpatient_mirror_latency_p95_seconds`), and `check_ingestion_pipeline_health` does not render the summary.

## Implementation constraints

- Keep `pipeline_health.py` strictly read-only and PHI-free.
- Do not add a `collect_pipeline_health` wrapper.
- Do not emit `HealthViolation` for the new informational-only metrics.

## Validation

- **Focused:** `./scripts/test-in-container.sh unit -k pipeline_health_record_change`
- **Project gates:** `quality-gate` and `uv run lint-imports` per `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] R1–R3 demonstrated by executable RED -> GREEN tests.
- [ ] `HealthResult.record_change` and `check_ingestion_pipeline_health` stdout output contain zero PHI/PII.
- [ ] `quality-gate` and `uv run lint-imports` pass with zero errors.

## Escalation conditions

Stop and return `BLOCKED_NEEDS_DECISION` if extending `HealthResult` or `check_ingestion_pipeline_health` breaks an existing consumer contract that cannot be preserved by the default field value.
