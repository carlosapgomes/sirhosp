# Slice 003: Census Row-Count Inflation Guard

## Identity

- **Slice:** 003 — Census row-count inflation guard
- **Change:** `harden-daily-statistics-events-and-census-integrity`
- **Task:** `../tasks.md` -> S3

## Objective

Add a deterministic baseline row-count inflation guard in
`apps/census/services.py` and enforce it at both census extraction
(`extract_census`) and daily-statistics photograph acceptance (`selection.py`
and `events.py`).

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/design.md` (Decision 2)
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/specs/census-extraction-completeness/spec.md`
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/specs/daily-statistics-reporting/spec.md`
- `apps/census/services.py` (`validate_census_completeness`, `validate_snapshot_completeness`)
- `apps/census/management/commands/extract_census.py`
- `apps/statistics_reports/selection.py` (`_accepted_census`)
- `apps/statistics_reports/events.py` (`_accepted_census`)
- `tests/unit/test_extract_census_summary_gate.py`
- `tests/integration/test_census_extraction_publication.py`
- `tests/integration/test_daily_statistics_materialization.py`

## Requirements

- **R1:** `validate_census_row_count_anomaly` in `apps/census/services.py`
  computes the rolling median of `baseline_row_counts`, accepts with
  `"insufficient_baseline"` when `< 3` baseline runs exist (or median `<= 0`),
  and rejects (`accepted=False`, `anomaly_status="rejected_inflated"`) if and only
  if BOTH `inflation_ratio > 0.12` AND `excess_rows > 80`.
- **R2:** `recent_accepted_census_row_counts` in `apps/census/services.py`
  returns the snapshot row counts of up to `10` most recent succeeded
  `census_extraction` runs strictly before `before` (excluding `exclude_run_id`
  and non-complete runs).
- **R3:** `extract_census` invokes the anomaly guard after
  `validate_census_completeness(parsed_rows)` and before
  `CensusSnapshot.objects.bulk_create`: on rejection, zero `CensusSnapshot` rows
  are persisted, the `IngestionRun` is marked `failed` with
  `failure_reason="invalid_payload"`, and stage metrics record aggregate-only
  zero-PHI fields (`row_count`, `baseline_median_row_count`, `inflation_ratio`,
  `crossed_local_midnight`, `anomaly_status`).
- **R4:** `_accepted_census` in both `apps/statistics_reports/selection.py` and
  `apps/statistics_reports/events.py` rejects any persisted census run failing
  `validate_census_row_count_anomaly` against its preceding accepted baseline,
  preventing already-persisted inflated photographs from being selected as
  opening, interior, or closing photographs on materialization or
  re-materialization.
- **R5:** No PHI (patient names, record numbers, beds, or clinical text) appears
  in error messages, stdout/stderr, or persisted `details_json` stage metrics.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                                                 | Secondary evidence (if needed) |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| R1          | Unit tests in `tests/unit/test_census_row_count_anomaly.py` covering cold start, within-threshold, small-fixture pass-through (`<= 80` excess), and dual-threshold rejection     | —                              |
| R2          | Integration test verifying `recent_accepted_census_row_counts` excludes failed/future/`exclude_run_id` runs and caps at 10                                                       | —                              |
| R3          | Integration test in `test_census_extraction_publication.py` verifying inflated CSV marks run `failed` (`invalid_payload`), persists 0 snapshots, and logs zero-PHI stage metrics | —                              |
| R4          | Integration test in `test_daily_statistics_materialization.py` verifying historical inflated opening/interior run is excluded by `selection.py` and `events.py`                  | —                              |
| R5          | Assertions in unit/integration tests verifying `details_json` and error output contain only aggregate keys/values                                                                | —                              |

## Expected blast radius

```yaml
expected_files:
  - apps/census/services.py
  - apps/census/management/commands/extract_census.py
  - apps/statistics_reports/selection.py
  - apps/statistics_reports/events.py
  - tests/unit/test_census_row_count_anomaly.py
  - tests/integration/test_census_extraction_publication.py
  - tests/integration/test_daily_statistics_materialization.py
out_of_scope:
  - automation/source_system/
  - apps/census/stale_admissions.py
  - apps/census/record_change.py
  - apps/census/admissions_recovery.py
  - migrations
```

Preserved behavior: existing minimum 40-sector completeness gate, extraction
summary validation, `validate_snapshot_completeness` contract for unrelated
pipelines, small synthetic fixture tests (`<= 80` excess rows), and cold-start
acceptance (`< 3` prior runs) remain intact.

## Failing-before plan

- **Surface:** TDD (`pytest` unit + integration)
- **Target:** `tests/unit/test_census_row_count_anomaly.py`,
  `tests/integration/test_census_extraction_publication.py`,
  `tests/integration/test_daily_statistics_materialization.py`
- **Expected failure:** `validate_census_row_count_anomaly` does not exist yet;
  inflated CSV (`810 -> 1009` rows) currently persists `CensusSnapshot` rows
  and an inflated historical run (`810 -> 1009` rows) is currently accepted by
  `select_daily_statistics_window` / `derive_report_events`.

## Implementation constraints

- Do not modify `validate_snapshot_completeness` signature or add DB baseline
  queries inside it; keep the anomaly guard explicit in `extract_census`,
  `selection.py`, and `events.py`.
- Compute `crossed_local_midnight` using `America/Bahia` local dates between run
  start/capture timestamps.

## Validation

- **Focused:** `./scripts/test-in-container.sh unit tests/unit/test_census_row_count_anomaly.py` and `./scripts/test-in-container.sh integration tests/integration/test_census_extraction_publication.py tests/integration/test_daily_statistics_materialization.py`
- **Project gates:** conforme `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R5 are demonstrated by executable tests
      showing `RED -> GREEN`, zero regressions in preserved behavior, and all
      applicable `AGENTS.md` gates green.
- [ ] Otherwise stop and return `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se houver contradição no contrato,
decisão de produto/arquitetura/segurança/persistência não aprovada ou expansão
material de escopo.
