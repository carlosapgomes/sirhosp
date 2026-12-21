# Slice 001: Patient Source Alias and Hardened Merge

## Identity

- **Slice:** 001 — `PatientSourceAlias`, alias-aware lookups, hardened `merge_patients`, and operator CLI
- **Change:** `harden-patient-record-change-continuity`
- **Task:** `../tasks.md` -> S1

## Objective

Persist historical `patient_source_key` values in `PatientSourceAlias`, resolve aliases across reconciliation/discharges/search/ingestion, harden `merge_patients` with an exhaustive reverse-FK registry and structural `PatientMergeOperation` rollback, fix `PatientAdmin`, and expose `consolidate_patient_record_change`.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-patient-record-change-continuity/design.md` — Decisions D1 and D2
- `apps/patients/models.py` (`Patient`, `AdmissionSourceAlias`, `AdmissionMergeOperation`, `PatientIdentifierHistory`)
- `apps/patients/services.py` (`search_patients`, `merge_patients`)
- `apps/patients/admission_merge.py` (`merge_admissions`, reverse-relation registry pattern)
- `apps/patients/admin.py` (`PatientAdmin.merge_selected_patients`)
- `apps/patients/reconciliation.py` (`decide_discharge_match`)
- `apps/discharges/services.py` (`process_discharges`)
- `apps/ingestion/services.py` (`_upsert_patient`)

## Requirements

- **R1** Add `PatientSourceAlias` (`uq_patient_source_alias_key` on `(source_system, alias_key)`), `PatientMergeOperation` (structural-only audit, zero PHI/PII), and `PatientRecordChangeCase` schema in `apps/patients/migrations/0007_patient_record_change_continuity.py` (no `Patient.merged_into`).
- **R2** Implement `resolve_patient_by_source_key(source_key, *, source_system="tasy")` in `apps/patients/services.py` (current key first, then `PatientSourceAlias`) and wire it into `decide_discharge_match`, `process_discharges`, `search_patients`, and `_upsert_patient`.
- **R3** Implement `apps/patients/patient_merge.py` (with `apps/patients/services.py::merge_patients` delegating): runtime exhaustive check of `Patient._meta.related_objects` raising `UnhandledPatientRelation` on any unknown concrete FK; row locks in PK order; `PatientMovement` deduplication on `(movement_date, sector)` preserving non-null `source_movement_at` + sequence recalculation; demographic gap-filling without overwriting non-empty fields; `PatientSourceAlias` + `PatientIdentifierHistory` (`patient_merge`) creation; optional atomic same-date `merge_admissions` keeping the older admission PK canonical; cancelling `queued` runs for the dead key (`superseded_patient_key`); structural `PatientMergeOperation`; and `rollback_patient_merge(operation_uuid)`.
- **R4** Update `PatientAdmin` so it never blindly keeps lowest PK, and implement `apps/patients/management/commands/consolidate_patient_record_change.py` (`--old-key`, `--new-key`, `--dry-run` default, `--apply`, `--rollback <uuid>`).

## Requirement to evidence matrix

| Requirement | Primary evidence                                                                                                                                                 | Secondary evidence (if needed)               |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| R1          | Unit/integration migration + unique constraint test                                                                                                              | `manage.py makemigrations --check --dry-run` |
| R2          | Unit tests for `resolve_patient_by_source_key`, `decide_discharge_match`, `process_discharges`, `search_patients`, `_upsert_patient`                             | `uv run lint-imports`                        |
| R3          | Integration/unit tests for full relation transfer, `PatientMovement` dedup, `UnhandledPatientRelation`, `merge_admissions` pairing, and `rollback_patient_merge` | Drift-rejection test on rollback             |
| R4          | CLI tests for `--dry-run`, `--apply`, `--rollback`, and `PatientAdmin` test                                                                                      | —                                            |

## Expected blast radius

```yaml
expected_files:
  - apps/patients/models.py
  - apps/patients/migrations/0007_patient_record_change_continuity.py
  - apps/patients/patient_merge.py
  - apps/patients/services.py
  - apps/patients/admin.py
  - apps/patients/reconciliation.py
  - apps/patients/management/commands/consolidate_patient_record_change.py
  - apps/discharges/services.py
  - apps/ingestion/services.py
  - tests/unit/test_patient_alias_and_merge.py
  - tests/integration/test_patient_record_change_merge.py
out_of_scope:
  - apps/census/services.py
  - apps/census/record_change.py
  - apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py
  - apps/ingestion/pipeline_health.py
```

Preserved behavior: `Admission` identity and `merge_admissions` fail-closed guarantees remain unchanged; existing `merge_patients(keep=..., merge=...)` callers remain compatible.

## Failing-before plan

- **Surface:** TDD (`pytest` unit + integration)
- **Target:** `tests/unit/test_patient_alias_and_merge.py` and `tests/integration/test_patient_record_change_merge.py`
- **Expected failure:** `PatientSourceAlias` / `PatientMergeOperation` / `resolve_patient_by_source_key` do not exist; `merge_patients` deletes `PatientMovement` and `PatientIdentifierHistory` via cascade.

## Implementation constraints

- Respect `import-linter` rules: `apps.patients` must not import `services_portal` or `upstream_api`; import `ClinicalEvent` lazily inside functions to keep `apps.clinical_docs` a leaf app.
- Never store names, record numbers, CPFs, or clinical text in `PatientMergeOperation` JSON payloads.

## Validation

- **Focused:** `./scripts/test-in-container.sh unit -k patient_alias_and_merge` and `./scripts/test-in-container.sh integration -k patient_record_change_merge`
- **Project gates:** `quality-gate`, `integration`, and `uv run lint-imports` per `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] R1–R4 demonstrated by executable RED -> GREEN tests.
- [ ] `PatientMergeOperation` contains zero PHI/PII and `rollback_patient_merge` restores state or fails atomically on drift.
- [ ] `quality-gate`, `integration`, and `uv run lint-imports` pass with zero errors.

## Escalation conditions

Stop and return `BLOCKED_NEEDS_DECISION` if an unexpected reverse FK on `Patient` is discovered or if any existing caller requires conflicting merge semantics.
