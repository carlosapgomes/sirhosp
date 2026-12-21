# ingestion-pipeline-health Delta Specification

## ADDED Requirements

### Requirement: Pipeline health exposes zero-PHI record-change and priority-latency aggregates

Aggregate pipeline health diagnostics SHALL extend `HealthResult` returned by `evaluate_pipeline_health` with a dedicated frozen dataclass `RecordChangeHealthStats` (defaulted on `HealthResult`, field `record_change`), without introducing a `collect_pipeline_health` wrapper. `RecordChangeHealthStats` SHALL include:

- `by_status: tuple[tuple[str, int], ...]` with `PatientRecordChangeCase` counts grouped by `status` (following `StaleCaseBreakdownStats`);
- `open_count: int` with the explicit count of open `PatientRecordChangeCase` rows (`resolved_at__isnull=True`);
- `repeated_invalid_payload_records: int` with the count of distinct `patient_record` keys with 3 or more consecutive `invalid_payload` `admissions_only` failures in the health window;
- `new_inpatient_mirror_latency_p95_seconds: float | None` with the p95 of `finished_at - queued_at` for succeeded `admissions_only` runs with `priority >= PRIORITY_NEW_INPATIENT` (`None` when there are no samples in the window, following `FullSyncStats.failure_percent`).

All new metrics SHALL be informational-only in this delivery and MUST NOT trigger `HealthViolation` thresholds. `check_ingestion_pipeline_health` SHALL render the aggregated zero-PHI summary to stdout without exposing patient names or record numbers.

#### Scenario: Health report summarizes record-change cases, repeated invalid payloads, and mirror latency

- **WHEN** `evaluate_pipeline_health` runs with open record-change cases, a key with 3 consecutive `invalid_payload` failures, and completed high-priority `admissions_only` runs
- **THEN** `HealthResult.record_change` includes `by_status`, `open_count`, `repeated_invalid_payload_records`, and `new_inpatient_mirror_latency_p95_seconds` (`None` when empty), no `HealthViolation` is emitted for these informational metrics, and `check_ingestion_pipeline_health` renders only aggregate counts and durations with zero `patient_record` strings or patient names.
