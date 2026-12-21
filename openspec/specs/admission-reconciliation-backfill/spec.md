# admission-reconciliation-backfill Specification

## Purpose

Provide a deterministic, bounded historical reconciliation backfill: dry-run by default, approved cohorts only, canary-capped apply batches with per-item operation and batch UUIDs, and atomic rollback of whole batches.

## Requirements

### Requirement: Backfill is dry-run by default and bounded on apply

The system SHALL provide a deterministic reconciliation backfill that performs
no mutation unless apply is explicit and requires a positive limit for every
applied batch.

#### Scenario: Default invocation is non-mutating

- **WHEN** an operator runs the backfill without `--apply`
- **THEN** it prints only aggregate candidate counts by cohort
- **AND** creates, updates or merges no clinical record

#### Scenario: Applied batch requires limit and backup reference

- **WHEN** the operator requests apply without a positive limit or identified
  backup reference
- **THEN** the command fails before mutation

#### Scenario: Initial canary is limited

- **WHEN** the first production apply is authorized
- **THEN** the runbook limits it to at most 50 patients
- **AND** requires validation before a later limit may increase to at most 100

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

### Requirement: Backfill order is deterministic

The operational order MUST be source-confirmed duplicate resolution, exact
hospital discharges, mirror-confirmed exits, deaths with date-confirmed
evidence and finally manual review of ambiguous cases.

#### Scenario: Multiple cohorts are selected

- **WHEN** one plan contains candidates from more than one cohort
- **THEN** duplicate resolution completes before exit reconciliation
- **AND** mirror-exit reconciliation runs after exact discharge replay
- **AND** ambiguous cases are never pulled into automatic cohorts by fallback

### Requirement: Every applied change is reversible

Backfill apply SHALL use the same append-only reconciliation and merge audits as
online processing. Each item SHALL have an operation UUID and each applied
command SHALL assign one batch UUID that groups its ordered item operations;
command-level rollback MUST use the batch UUID atomically.

#### Scenario: Applied batch succeeds

- **WHEN** a bounded command modifies admissions
- **THEN** every item has before and after state plus operation UUID
- **AND** one batch UUID groups the exact ordered operation UUIDs
- **AND** audit retention is indefinite

#### Scenario: Operator requests batch rollback

- **WHEN** every grouped item still matches its recorded operation post-state
- **THEN** rollback by batch UUID restores all grouped operations atomically in
  reverse order
- **AND** records append-only rollback events linked to the batch UUID

#### Scenario: One item rollback is requested outside backfill

- **WHEN** an authorized operator targets one online operation UUID
- **THEN** only that operation is validated and reversed
- **AND** it cannot be mistaken for a whole backfill batch

#### Scenario: Mirror-exit rollback restores the evidence

- **WHEN** a mirror-exit item is rolled back by batch or operation
- **THEN** the linked discharge record returns to its prior status in the same
  transaction as the reversal event
- **AND** the admission keeps its mirrored `discharge_date` untouched
- **AND** the canonical series keeps counting the admission while its latest
  reconciled exit event remains `hospital_discharge` (documented asymmetry:
  reverting the provenance registration does not revert the mirrored exit)

#### Scenario: Rollback precondition fails

- **WHEN** a later incompatible mutation exists
- **THEN** no part of the rollback is applied
- **AND** the conflict is reported without patient identity in command output

### Requirement: Production execution is separately authorized

Implementation completion SHALL NOT execute the production backfill; the
runbook MUST require an identified backup, benchmark decision, explicit
operator approval and pause between initial batches.

#### Scenario: Change implementation completes

- **WHEN** code, tests and documentation are accepted
- **THEN** no production admission has been changed by the implementation
  workflow

#### Scenario: Benchmark permits normal operation

- **WHEN** bounded benchmark results stay within documented database, queue and
  source-system thresholds
- **THEN** an operator may authorize limited backfill during normal operation

#### Scenario: Benchmark is inconclusive or unsafe

- **WHEN** thresholds are exceeded or evidence is incomplete
- **THEN** apply remains blocked pending a maintenance window

### Requirement: Summary refresh is a later operation

Admissions changed by backfill SHALL be identifiable for a separate bounded
summary refresh and MUST NOT start summary generation inside the reconciliation
transaction.

#### Scenario: Backfill closes admissions

- **WHEN** a batch succeeds
- **THEN** its audit identifies affected canonical admissions
- **AND** no summary pipeline is started transactionally

#### Scenario: Operator refreshes summaries later

- **WHEN** reconciliation validation is complete
- **THEN** the runbook provides a separate bounded summary refresh step

### Requirement: Stale-pair remediation selects only the simple cohort

A dedicated stale-pair operation SHALL select only canonical two-row groups
of one patient and source system, on one local admission date, with identical
known admission starts, one open and one valid closed row, and an associated
open suspicion case. Other backfill cohorts MUST NOT be applied implicitly.

#### Scenario: Simple pair is planned deterministically

- **WHEN** local data contains an eligible two-row group with an open case
- **THEN** the group is planned in deterministic oldest-pair order
- **AND** the inspected candidate count is bounded before source access

#### Scenario: Complex or unrelated data is excluded

- **WHEN** a group contains three or more canonical rows, different starts,
  two open rows, no open case or an invalid closed period
- **THEN** it is excluded from this operation
- **AND** no discharge, death or mirror-exit cohort is selected as fallback

#### Scenario: Relations prevent a safely reversible merge

- **WHEN** either row has an active clinical pending item, conflicting
  singleton or alias ownership, or unsupported relation state
- **THEN** the pair is excluded with a reason and remains unchanged
- **AND** the operation does not silently repair those relations

### Requirement: Stale-pair execution is dry-run by default and canary bounded

The dedicated operation SHALL plan without source access or database mutation
by default. Source-check and apply modes MUST be explicit and limited to at
most twenty inspected pairs. Apply requires a backup reference, label and
maintenance acknowledgment; without a validated canary reference its cap is
five.

#### Scenario: Default invocation is local and non-mutating

- **WHEN** the operator invokes the command without source-check or apply
- **THEN** it prints aggregate local candidate and exclusion counts
- **AND** performs no source login, database writes or job scheduling

#### Scenario: Invalid authorization arguments are refused early

- **WHEN** source access has no positive limit, apply lacks required
  references, incompatible modes are combined, or the limit exceeds its cap
- **THEN** the command fails before source access and mutation

#### Scenario: Later batch references this operation's validated canary

- **WHEN** apply requests more than five and at most twenty inspected pairs
- **THEN** it requires an explicit operator-attested reference to an intact,
  non-reverted 1–5 item canary of this operation
- **AND** an unrelated historical batch cannot authorize the larger limit
- **AND** stale-pair batches do not raise the historical backfill's own cap

#### Scenario: Some inspected candidates are refused

- **WHEN** source checks refuse part of the bounded selection
- **THEN** only the confirmed eligible subset can enter apply
- **AND** the command does not inspect replacements beyond the requested
  candidate limit
- **AND** zero eligible pairs creates no successful canary audit

### Requirement: Stale-pair apply revalidates before one atomic batch

Targeted apply SHALL serialize competing invocations and require a coordinated
writer maintenance window. It MUST read the source outside clinical
transactions, then lock and revalidate all selected local state and evidence
freshness before applying the eligible subset as one atomic batch.

#### Scenario: Another remediation invocation owns the lock

- **WHEN** an invocation cannot acquire its operation coordination lock
- **THEN** it refuses without unbounded waiting or starting another capture

#### Scenario: Active work or local drift invalidates the plan

- **WHEN** equivalent ingestion work is active, local cohort state changes,
  or confirmation expires before apply
- **THEN** affected preconditions prevent the write
- **AND** drift discovered during locked batch revalidation aborts the
  entire batch with zero committed merges

#### Scenario: A batch item fails after another item has started

- **WHEN** a merge or case transition fails inside an applied batch
- **THEN** every item in that batch is rolled back transactionally
- **AND** no partial batch or success audit is committed

### Requirement: Stale-pair batches use identifiable reversible audit

Each applied stale-pair batch SHALL identify its operation kind, ordered merge
operations, backup and operator references in existing audit payloads.
Existing operation and batch rollback MUST include associated suspicion-case
transitions and remain all-or-nothing on incompatible later mutation.

#### Scenario: Batch succeeds and is rolled back

- **WHEN** a batch succeeds and its complete post-state remains compatible
- **THEN** rollback by its batch UUID reverses merges and recorded case
  transitions in reverse item order atomically
- **AND** the original audit and sanctioned rollback marks are retained

#### Scenario: Later mutation blocks rollback

- **WHEN** a recorded admission, transferred relation or suspicion case no
  longer matches the operation's rollback preconditions
- **THEN** rollback refuses with a sanitized conflict
- **AND** no subset of the batch is reversed

#### Scenario: Existing historical backfill remains compatible

- **WHEN** an older audit lacks stale-pair case-transition metadata
- **THEN** its existing interpretation and rollback behavior are preserved
- **AND** the new command does not weaken freshness rules in the general
  backfill planner

### Requirement: Stale-pair production execution requires a separate decision

Implementation of stale-pair remediation MUST NOT execute production source
checks or apply. The operational runbook SHALL require an authorized window,
verified backup, writer coordination, canary validation and a checkpoint
between later batches; completion MUST NOT imply that all backlog or the
global health alarm has been cleared.

#### Scenario: Implementation and gates complete

- **WHEN** code, synthetic tests and runbook are accepted
- **THEN** no production pair has been queried or changed by that workflow
- **AND** source verification and apply remain separately authorized

#### Scenario: Production canary is inspected

- **WHEN** an operator authorizes a canary of up to five pairs
- **THEN** its evidence checks canonical uniqueness, relation preservation,
  case completion and audit before any larger batch
- **AND** summary generation remains a separately authorized later operation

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
