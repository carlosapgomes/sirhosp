# Spec Delta

## MODIFIED Requirements

### Requirement: Automatic backfill uses only approved cohorts

The backfill SHALL automatically process only source-confirmed duplicate pairs,
exit records with matching admission date and valid `saida_em`,
mirror-confirmed exits, and deaths with date-confirmed evidence — a complete
datetime plus one compatible admission, or a date-only death that uniquely
matches one admission at date granularity.

#### Scenario: Exact discharge cohort is eligible

- **WHEN** a discharge record has valid `saida_em`
- **AND** one canonical admission has the same patient and local admission date
- **THEN** it is eligible for automatic reconciliation

#### Scenario: Confirmed duplicate cohort is eligible

- **WHEN** an open/closed pair has fresh source confirmation of one episode
- **THEN** it is eligible for automatic merge before discharge replay

#### Scenario: Mirror-exit cohort is eligible

- **WHEN** a discharge record is still `pending` and is not eligible for the
  exact discharge cohort
- **AND** its patient resolves uniquely and exactly one canonical
  admission of that patient is already closed with a `discharge_date`
  whose interval contains the record's `alta_em`
- **AND** the patient has no canonical open admission on the same
  `America/Bahia` local admission date
- **THEN** it is eligible for automatic mirror-exit reconciliation that
  emits the provenance event without mutating the admission

#### Scenario: Mirror-exit is blocked by same-day open twin

- **WHEN** a pending discharge record has a closed candidate admission in the
  mirrored interval
- **AND** the patient also holds a canonical open admission on the same
  `America/Bahia` local admission date
- **THEN** the record is excluded from `mirror_exits` and counted under
  `mirror_ambiguous` for duplicate-pair or operator resolution

#### Scenario: Mirror ambiguity is excluded

- **WHEN** a pending discharge record has more than one closed candidate
  admission in the mirrored interval, or its patient does not resolve
- **THEN** it is excluded from automatic apply and counted for manual
  review with an explicit mirror reason

#### Scenario: Complete death cohort is eligible

- **WHEN** death evidence has a complete datetime and uniquely matches an
  admission
- **THEN** it is eligible for automatic reconciliation as `death`

#### Scenario: Date-only death cohort is eligible

- **WHEN** death evidence has no source hour and exactly one admission's
  known period contains the death's local date
- **THEN** it is eligible for automatic reconciliation as `death` at date
  precision
- **AND** the applied event carries the date-only precision marker

#### Scenario: Ambiguous date-only death stays manual

- **WHEN** death evidence has no source hour and more than one admission's
  known period contains the death's local date
- **THEN** it is counted for manual review and never applied automatically

#### Scenario: Non-exact temporal match is excluded

- **WHEN** evidence is only temporally compatible but admission date differs
- **THEN** it is excluded from automatic apply and exposed for manual review

#### Scenario: Exit report is absent

- **WHEN** an open admission outside the census has no usable exit evidence
- **THEN** it is excluded from automatic closure
- **AND** remains eligible for source confirmation and manual review

## ADDED Requirements

### Requirement: Bounded operator resolution of ambiguous duplicate discharges

The system SHALL provide a dry-run-by-default, bounded, batch-UUID-reversible
management command to apply `DischargeRecord.saida_em` to canonical open
admissions in verified duplicate-pair cohorts (pending discharge or prior
`mirror_exit` linkage on a closed same-day twin).

#### Scenario: Dry-run reports eligible count without mutating

- **WHEN** an operator invokes `resolve_ambiguous_duplicate_discharges`
  without `--apply`
- **THEN** it prints aggregate eligible and excluded counts only (zero patient
  identity)
- **AND** writes no `Admission`, `DischargeRecord`, or `ReconciliationEvent`

#### Scenario: Bounded apply writes audited reversible exits

- **WHEN** an operator invokes `resolve_ambiguous_duplicate_discharges` with
  `--apply`, `--limit`, `--label`, and `--backup-ref`
- **THEN** each eligible item passes pre-write invariants under row locks and
  applies `saida_em` with `reason_code="operator_resolved_ambiguous"` inside a
  shared `backfill_batch_payload` batch UUID
- **AND** the entire batch is reversible via `rollback_admission_reconciliation`
