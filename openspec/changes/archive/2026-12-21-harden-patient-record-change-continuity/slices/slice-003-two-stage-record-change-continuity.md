# Slice 003: Two-Stage Record-Change Continuity

## Identity

- **Slice:** 003 — Two-stage census detection, Gold/Silver auto-consolidation, and dead-key short-circuit
- **Change:** `harden-patient-record-change-continuity`
- **Task:** `../tasks.md` -> S3

## Objective

Detect record-change candidates during accepted census processing (including pre-existing definitive `Patient` rows), auto-consolidate after `admissions_only` and `demographics_only` only on Gold or Silver strong evidence (failing closed on conflicts or provisional newborn names), and stop `invalid_payload` retries on superseded keys.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-patient-record-change-continuity/design.md` — Decisions D4 and D5
- `apps/patients/models.py` (`PatientRecordChangeCase`, `PatientSourceAlias`)
- `apps/patients/patient_merge.py` (from S1)
- `apps/census/services.py` (`process_census_snapshot`)
- `apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py` (`_process_admissions_only`, `_process_demographics_only`)

## Requirements

- **R1** Implement `apps/census/record_change.py` and invoke it from `process_census_snapshot` on accepted complete snapshots when a preceding accepted run exists: inspect occupied `new_key` rows absent in the preceding photo that have zero canonical open admissions (new or pre-existing `Patient`), open `PatientRecordChangeCase(status="pending_confirmation")` only when a unique vanished `old_patient` matches normalized name, `(setor, leito)`, and single open admission local date (`America/Bahia`), and return `new_key` for `PRIORITY_RECORD_CHANGE` enqueueing.
- **R2** Implement `apps/patients/record_change.py` and invoke it after `admissions_only` or `demographics_only` succeeds for a `new_key` with a pending case: wait until both intents have succeeded at or after `case.created_at`; verify matching open-episode local date; fail closed to `status="conflict"` if any non-empty strong field (`cpf`, `cns`, `date_of_birth`, normalized `mother_name`) diverges; auto-consolidate only on **Gold** (`cpf`, `cns`, or `date_of_birth` + normalized `mother_name`) or **Silver** (exact `admission_date` timestamp, same `(setor, leito)`, normalized name, and non-provisional name excluding `RN DE`, `"RN "`, `RECEM NASCIDO`, `FILHO DE`, `GEMELAR`); otherwise mark `status="manual_review_required"`.
- **R3** In `process_ingestion_runs_persistent_session.py::_process_admissions_only`, when `EmptyAdmissionsSnapshotError` occurs for a `patient_record` already in `PatientSourceAlias`, finalize the run with `failure_reason="superseded_patient_key"` and `next_retry_at=None` (no retry).

## Requirement to evidence matrix

| Requirement | Primary evidence                                                                                                                                                      | Secondary evidence (if needed) |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| R1          | Unit/integration test covering both brand-new and pre-existing definitive `Patient` rows, plus ambiguous-bed negative test                                            | —                              |
| R2          | Integration tests covering Gold auto-merge, Silver auto-merge, `conflict` on CPF/DOB/mother divergence, and `manual_review_required` on `RN DE ...` provisional names | —                              |
| R3          | Unit/integration test proving `EmptyAdmissionsSnapshotError` on an aliased key sets `superseded_patient_key` and `next_retry_at=None`                                 | —                              |

## Expected blast radius

```yaml
expected_files:
  - apps/census/record_change.py
  - apps/census/services.py
  - apps/patients/record_change.py
  - apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py
  - tests/unit/test_record_change_detection.py
  - tests/integration/test_record_change_workflow.py
out_of_scope:
  - apps/ingestion/pipeline_health.py
  - apps/services_portal/views.py
```

Preserved behavior: Rejected or incomplete census snapshots never trigger detection; `encounter_fallback` behavior for non-aliased keys remains unchanged; `demographics_only` identity mismatch guard stays intact.

## Failing-before plan

- **Surface:** TDD (`pytest` unit + integration)
- **Target:** `tests/unit/test_record_change_detection.py` and `tests/integration/test_record_change_workflow.py`
- **Expected failure:** Census creates parallel unlinked `Patient` / duplicate `Admission`, never opens `PatientRecordChangeCase`, and loops `invalid_payload` retries on the dead key.

## Implementation constraints

- Wrap Stage 2 auto-consolidation in `transaction.atomic()` with `select_for_update()` on `PatientRecordChangeCase` so concurrent worker completions (`admissions_only` and `demographics_only` finishing simultaneously) never double-merge.
- Never include real patient data in tests or logs.

## Validation

- **Focused:** `./scripts/test-in-container.sh unit -k record_change_detection` and `./scripts/test-in-container.sh integration -k record_change_workflow`
- **Project gates:** `quality-gate`, `integration`, and `uv run lint-imports` per `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] R1–R3 demonstrated by executable RED -> GREEN tests.
- [ ] Concurrent worker completion cannot double-merge a `PatientRecordChangeCase`.
- [ ] `quality-gate`, `integration`, and `uv run lint-imports` pass with zero errors.

## Escalation conditions

Stop and return `BLOCKED_NEEDS_DECISION` if `process_census_snapshot` lacks preceding accepted run metadata needed for bed comparison or if Silver-tier timestamp precision is unavailable in `Admission`.
