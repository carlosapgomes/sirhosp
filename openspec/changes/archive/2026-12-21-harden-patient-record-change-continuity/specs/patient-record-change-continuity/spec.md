# patient-record-change-continuity Specification

## Purpose

Maintain patient and admission continuity when the source system changes or unifies a patient's record number (`prontuario`), without silently merging homonyms or provisional newborn records.

## ADDED Requirements

### Requirement: Patient source key aliases resolve consistently across lookups

The system SHALL persist historical `patient_source_key` values in `PatientSourceAlias` with a unique `(source_system, alias_key)` constraint and resolve both current and aliased keys via `resolve_patient_by_source_key`.

#### Scenario: Lookup by superseded record key resolves canonical patient

- **WHEN** `PatientSourceAlias` maps `("tasy", "OLD123")` to a `Patient` whose current `patient_source_key` is `"NEW456"`
- **THEN** `resolve_patient_by_source_key("OLD123", source_system="tasy")` returns that canonical `Patient`
- **AND** `search_patients("OLD123")` includes that canonical `Patient` without duplicating rows.

### Requirement: Patient merge preserves all relations and supports structural rollback

Patient consolidation SHALL enforce an exhaustive reverse-FK registry, lock both rows, deduplicate `PatientMovement` on `(movement_date, sector)`, preserve `PatientIdentifierHistory`, create `PatientSourceAlias`, optionally merge matching open admissions keeping the older PK canonical, cancel queued runs for the dead key, and record a structural-only `PatientMergeOperation` supporting `rollback_patient_merge`.

#### Scenario: Merging dead-key patient into live-key patient preserves all history

- **WHEN** a patient with 1 open admission, 2 clinical events, 2 movements, and 1 identifier history row is merged into a live-key patient holding 1 overlapping movement and 1 duplicated same-day open admission
- **THEN** the live-key patient retains the older open admission as canonical with the duplicated admission marked `merged_into`, preserves all clinical events and identifier history, deduplicates the overlapping movement, gains a `PatientSourceAlias` for the old key, and records a zero-PHI `PatientMergeOperation`.

#### Scenario: Unclassified reverse relation fails closed before mutation

- **WHEN** `Patient._meta.related_objects` exposes an unclassified concrete reverse foreign key during merge
- **THEN** the merge raises `UnhandledPatientRelation` inside the transaction and leaves both patients untouched.

#### Scenario: PatientAdmin and CLI do not blindly keep the lowest primary key

- **WHEN** an operator consolidates a record change via `consolidate_patient_record_change` or `PatientAdmin`
- **THEN** `--dry-run` is the default, `--apply` keeps the specified live-key patient, and `--rollback <uuid>` reverses the structural merge atomically.

### Requirement: Two-stage record-change confirmation auto-merges only on Gold or Silver evidence

A pending `PatientRecordChangeCase` SHALL be evaluated only after both `admissions_only` and `demographics_only` succeed for the new key, failing closed to `conflict` on any strong demographic divergence and auto-consolidating only on Gold (`cpf`, `cns`, or `date_of_birth` + normalized `mother_name`) or Silver (exact `admission_date` timestamp, same `(setor, leito)`, normalized name, and non-provisional name).

#### Scenario: Gold or Silver confirmation auto-consolidates patient and open episode

- **WHEN** both `admissions_only` and `demographics_only` succeed for the new key with matching open admission local date, zero demographic conflicts, and either matching `cpf` (Gold) or exact `admission_date` timestamp on a non-provisional name in the same bed (Silver)
- **THEN** the system merges the old patient into the new patient, merges the duplicate open admission into the older canonical admission, marks the case `auto_merged`, and records `evidence_tier`.

#### Scenario: Demographic divergence or provisional newborn name never auto-merges

- **WHEN** non-empty `cpf`, `cns`, `date_of_birth`, or normalized `mother_name` diverges between the two patients, OR the name is a provisional newborn name (`RN DE ...`) without Gold identifiers
- **THEN** no merge is executed and the case transitions to `conflict` (on divergence) or `manual_review_required` (on insufficient proof).

### Requirement: Superseded record keys stop retrying empty admissions captures

When `admissions_only` raises `EmptyAdmissionsSnapshotError` for a `patient_record` already present in `PatientSourceAlias`, the worker SHALL finalize the run as failed with `failure_reason="superseded_patient_key"` and `next_retry_at=None`.

#### Scenario: Empty capture on superseded key does not schedule retry

- **WHEN** `admissions_only` receives an empty admissions list for a key mapped in `PatientSourceAlias`
- **THEN** the run is finalized with `failure_reason="superseded_patient_key"` and `next_retry_at=None`.
