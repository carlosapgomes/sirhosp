# Spec Delta

## MODIFIED Requirements

### Requirement: Census absence creates a conservative reconciliation case

The system SHALL observe absence and episode shadowing only across complete,
unambiguous current-census runs and MUST NOT use absence or shadowing to set
`Admission.discharge_date`. Each case SHALL record its `suspicion_kind`
(`census_absence` or `superseded_by_newer_open_admission`).

#### Scenario: Two complete censuses confirm absence

- **WHEN** a patient with a canonical open admission is absent from two
  consecutive accepted census runs
- **AND** at least 30 minutes elapsed between the first confirmed absence and
  evaluation
- **THEN** the system creates or advances one reconciliation case for the
  admission with `suspicion_kind` equal to `census_absence`
- **AND** does not change `Admission.discharge_date`

#### Scenario: Absence without prior transition is covered

- **WHEN** a canonical open admission has a known `admission_date` at least 24
  hours old
- **AND** the patient is absent in both the current accepted census run and the
  immediately preceding accepted census run without a prior present-to-absent
  transition
- **THEN** the system opens a `census_absence` case anchored on the current
  accepted census run
- **AND** requires a subsequent accepted census absence plus 30 minutes before
  enqueuing automatic source confirmation

#### Scenario: One census is insufficient

- **WHEN** the patient is absent from only one accepted census
- **THEN** the case does not become eligible for automatic source confirmation

#### Scenario: Incomplete or ambiguous census is ignored

- **WHEN** a census lacks minimum sector coverage or unique run provenance
- **THEN** it does not increment or reset an absence or shadowing sequence
- **AND** creates no reconciliation work

#### Scenario: Newer open admission shadows an older open admission

- **WHEN** a patient has multiple canonical open admissions with known
  `admission_date` ordered by `(admission_date, pk)`
- **AND** the newest open admission has elapsed at least 24 hours
- **THEN** every older open admission of that patient is treated as shadowed on
  each accepted census run even while the patient is present in the census
- **AND** its `StaleAdmissionCase` is created or advanced with `suspicion_kind`
  equal to `superseded_by_newer_open_admission`

#### Scenario: Patient reappears

- **WHEN** the patient reappears in an accepted census before an unshadowed
  census-only suspicion (`census_absence`) is processed
- **THEN** that suspicion is resolved without source mutation
- **AND** explicit exit evidence for a previous episode remains valid

#### Scenario: Patient reappearance does not resolve a shadowed case

- **WHEN** a patient appears in an accepted census while holding an open
  `StaleAdmissionCase` for a shadowed older admission
- **THEN** the shadowed admission's case is NOT resolved as `reappeared`
- **AND** explicit exit evidence for any episode remains valid

## ADDED Requirements

### Requirement: Source confirmation distinguishes open-in-source from missing-from-source

Automatic confirmation SHALL distinguish an admission still open in the source
system from an admission absent from a complete source capture, keeping both
labeled for hospital administrative review.

#### Scenario: Admission still present and open in source

- **WHEN** a succeeded `admissions_only` confirmation run records structural
  matched admission IDs and the case's admission ID is present in that set
  while `discharge_date` remains null
- **THEN** the case outcome is recorded as `conclusive_no_exit`
- **AND** the review queue labels it as open in the source system

#### Scenario: Admission missing from complete source capture

- **WHEN** a succeeded `admissions_only` confirmation run records structural
  matched admission IDs and the case's admission ID is absent from that set
  while `discharge_date` remains null
- **THEN** the case outcome is recorded as `missing_from_source`
- **AND** the system applies the 24-hour cooldown without closing
  `Admission.discharge_date`
- **AND** the review queue labels it as missing from source (possible
  cancellation)

#### Scenario: Review UI, CSV export, and integrity report expose suspicion kind and outcome

- **WHEN** an authorized reviewer inspects the reconciliation review queue,
  exports CSV, or runs the integrity report
- **THEN** `suspicion_kind` and the `conclusive_no_exit` vs
  `missing_from_source` distinction are exposed without leaking patient
  identity in logs or aggregate health outputs
