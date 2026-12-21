# admission-exit-reconciliation Delta Specification

## ADDED Requirements

### Requirement: Exit reconciliation resolves patients through recorded source-key aliases

When `decide_discharge_match` or `process_discharges` resolves a patient by `patient_record` and no current `Patient.patient_source_key` matches, it SHALL fall back to `PatientSourceAlias` via `resolve_patient_by_source_key` while keeping all admission-matching and fail-closed invariants unchanged.

#### Scenario: Discharge evidence referencing superseded key reconciles canonical admission

- **WHEN** discharge evidence arrives with `patient_record="OLD123"` and `PatientSourceAlias` maps `"OLD123"` to the canonical patient whose `patient_source_key` is `"NEW456"`
- **THEN** `decide_discharge_match` resolves that canonical patient and reconciles the matching open admission normally.
