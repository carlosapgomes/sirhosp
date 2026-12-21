# stale-admission-detection Specification

## Purpose

Detect admissions that stay open while absent from consecutive current censuses, creating conservative reconciliation cases with cooldowns and bounded confirmation queues; explicit exit evidence always takes precedence.

## Requirements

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

### Requirement: Explicit exit evidence bypasses census waiting

A uniquely matched `DischargeRecord.saida_em` SHALL be eligible for immediate
reconciliation without waiting for two absent censuses.

#### Scenario: Effective exit is available

- **WHEN** valid `saida_em` uniquely matches an admission
- **THEN** canonical exit reconciliation may run immediately
- **AND** census presence or absence does not replace the episode match

### Requirement: Official census is corroborative only

The official daily census SHALL be available to reviewers as additional
evidence but MUST NOT be required or treated as the primary source for closing
an admission.

#### Scenario: Censuses disagree

- **WHEN** the current census and official daily census disagree about one
  patient
- **THEN** the case remains subject to current-census timing and authoritative
  source confirmation
- **AND** no admission is closed from that disagreement alone

### Requirement: Confirmation queue is bounded and idempotent

Automatic stale-admission confirmation SHALL use PostgreSQL-backed
`admissions_only` runs, enqueue at most 100 patients per cycle and avoid active
or cooldown duplicates.

#### Scenario: Eligible case is enqueued

- **WHEN** a confirmed absence case has no active equivalent run
- **AND** its cooldown elapsed
- **THEN** one canonical `admissions_only` run is enqueued

#### Scenario: Active work already exists

- **WHEN** a queued or running admissions confirmation exists for the patient
- **THEN** no duplicate run is created

#### Scenario: Recent suspicion is cooling down

- **WHEN** fewer than 6 hours elapsed since a recent inconclusive attempt
- **THEN** the case is not enqueued again

#### Scenario: Conclusive no-discharge result is cooling down

- **WHEN** fewer than 24 hours elapsed since a conclusive source response that
  still contains no exit
- **THEN** the case is not enqueued again

#### Scenario: More than one hundred cases are eligible

- **WHEN** a cycle finds more than 100 eligible cases
- **THEN** at most 100 are enqueued in deterministic oldest-first order
- **AND** the remainder stay eligible for later cycles

### Requirement: Reconciliation review is permission-protected

The system SHALL define a dedicated reconciliation-review permission and show
patient names and record numbers only to authenticated users who hold it.

#### Scenario: Authorized reviewer opens the queue

- **WHEN** a user with the dedicated permission opens the review page
- **THEN** pending, ambiguous and conflicting cases include the patient name,
  record number and protected evidence needed for investigation

#### Scenario: Authenticated user lacks permission

- **WHEN** an authenticated user without the permission requests the review page
- **THEN** access is denied without disclosing case existence or identity

#### Scenario: Anonymous user requests the review page

- **WHEN** an anonymous user requests the review page
- **THEN** existing authentication behavior is preserved
- **AND** no patient information is disclosed

### Requirement: Authorized CSV export is ephemeral

The review queue SHALL support an authenticated, permission-checked CSV stream
that is generated on demand and is not persisted on the application server.

#### Scenario: Authorized user exports cases

- **WHEN** a reviewer with the dedicated permission requests CSV export
- **THEN** the response streams the filtered case data
- **AND** may include patient names and record numbers
- **AND** no residual export file is written to disk

#### Scenario: Export is logged safely

- **WHEN** an export succeeds or fails
- **THEN** logs contain only actor-independent aggregate outcome metadata
- **AND** contain no patient name, record number or CSV body

### Requirement: Daily integrity report is aggregate-safe

The system SHALL expose daily aggregate counts for open admissions outside the
census, unreconciled exits, ambiguities, duplicate candidates, missing coverage
and backlog age without logging patient identity.

#### Scenario: Integrity report runs

- **WHEN** the scheduled diagnostic evaluates reconciliation health
- **THEN** it reports each required aggregate and oldest backlog age
- **AND** does not print names, record numbers or clinical content

### Requirement: Confirmed pair remediation settles its open suspicion cases

When targeted source-confirmed pair remediation produces a closed canonical
episode, it SHALL resolve open suspicion cases attached to either pair member
as `exit_confirmed` within the merge transaction. Case ownership and history
MUST be preserved; previously resolved cases and cases outside that pair MUST
remain unchanged.

#### Scenario: Open admission is the oldest canonical row

- **WHEN** confirmed remediation closes the oldest row and incorporates its
  closed duplicate
- **THEN** open cases associated with either row are resolved atomically
- **AND** their admission foreign keys remain unchanged

#### Scenario: Open admission is the newer incorporated row

- **WHEN** the open row is incorporated into an older closed canonical row
- **THEN** its open case is resolved in the same transaction
- **AND** completion does not depend on a later sweep that excludes merged
  admissions

#### Scenario: Case was previously resolved

- **WHEN** a case associated with the pair already has a resolution
- **THEN** the operation preserves its reason and timestamps
- **AND** cases of unrelated admissions are never resolved by this batch

#### Scenario: Confirmation refuses the pair

- **WHEN** fresh confirmation is missing, ambiguous or divergent
- **THEN** the case remains open without a fabricated exit or resolution

### Requirement: Pair remediation records and reverses its case transitions

Targeted remediation SHALL record each changed case's structural pre-state
and post-state in the merge audit at creation. Rollback MUST restore those
transitions together with the merge, or refuse the entire operation on drift.
This MUST NOT change the general KEEP ownership policy or resolve cases from
unrelated historical merges.

#### Scenario: Case completion is audited

- **WHEN** the targeted merge resolves a case
- **THEN** its structural before and after resolution state is recorded in
  the same operation audit
- **AND** no patient identity or clinical text is duplicated in that payload

#### Scenario: Rollback restores an unresolved case

- **WHEN** the merge and its recorded cases still match the post-state
- **THEN** rollback restores the original case state and admission relations
  atomically with the admission state
- **AND** no admission is reopened while its case falsely remains resolved

#### Scenario: Case changes or a new case appears before rollback

- **WHEN** a recorded case changes, disappears or changes ownership, or a new
  case on the pair breaks the audited boundary
- **THEN** rollback refuses without any partial reversal

#### Scenario: Normal stale detection remains unchanged

- **WHEN** census observation and confirmation run outside this targeted
  remediation
- **THEN** the existing absence, cooldown, queue and merged-row freeze rules
  remain unchanged
- **AND** this change does not redefine `conclusive_no_exit` globally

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
