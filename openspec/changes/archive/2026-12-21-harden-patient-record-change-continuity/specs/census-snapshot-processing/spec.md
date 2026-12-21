# census-snapshot-processing Delta Specification

## ADDED Requirements

### Requirement: Accepted complete snapshots detect record-change candidates across new and pre-existing patients

When `process_census_snapshot` processes an accepted complete snapshot with a preceding accepted census run, it SHALL inspect every occupied `prontuario` absent in the preceding photo that has zero canonical open admissions (whether newly created or pre-existing) and open a `PatientRecordChangeCase` when a unique vanished patient matches normalized name, `(setor, leito)`, and single open admission local date.

#### Scenario: Pre-existing definitive record appearing in census triggers candidate case

- **WHEN** an occupied patient with a pre-existing `Patient` row (no open admissions) appears in a bed where another patient with the same normalized name and matching `data_internacao` (`America/Bahia`) vanished since the preceding accepted snapshot
- **THEN** a `PatientRecordChangeCase` is created with `status="pending_confirmation"` linking the old and new keys.

#### Scenario: Ambiguous bed or multiple candidates do not open a candidate case

- **WHEN** zero or more than one vanished patient matches name, `(setor, leito)`, and `data_internacao`
- **THEN** no `PatientRecordChangeCase` is created for that census row.

### Requirement: Census snapshot enqueues prioritize new inpatients and record-change candidates

When `process_census_snapshot` enqueues `admissions_only` and `demographics_only` runs for occupied patients, patients with zero canonical open admissions SHALL be enqueued with `PRIORITY_NEW_INPATIENT` and detected record-change candidates with `PRIORITY_RECORD_CHANGE`.

#### Scenario: Record-change and new-inpatient runs receive higher priority than routine refreshes

- **WHEN** a census batch contains a record-change candidate, a new inpatient without open admissions, and an existing inpatient with an open admission
- **THEN** their queued runs receive `PRIORITY_RECORD_CHANGE` (20), `PRIORITY_NEW_INPATIENT` (10), and `PRIORITY_NORMAL` (0) respectively.
